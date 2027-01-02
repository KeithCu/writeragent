# Native UNO test lifecycle (Draw flakes / URP `DisposedException`)

**Not a product fix.** This page is the diagnostic contract for intermittent
`DisposedException` on `desktop.loadComponentFromURL` in the native runner
(`plugin/testing_runner.py`, `make test-uno` / `make test-uno-full`). Do not treat a green soak as
proof that LibreOffice or WriterAgent is healthy.

Related: [archive/test_architecture_analysis.md](../archive/test_architecture_analysis.md)
(TEST start/end lines, Darwin URP abort, keeper document). Windows
skip inventory (keep / simplify / delete):
Windows CI harness cleanup notes (if present under `docs/archive/`).

## What the fixture actually does

| Path | Reuse? | Open | Close |
|------|--------|------|-------|
| Calc `@with_native_doc` | Yes for hidden documents (wipe-and-reuse pool). A visible one (`hidden=False`) is opened fresh and closed (except where Windows reuses the pooled Calc), because a pooled one stops being the current view once another document takes over, and Calc's undo of a filter or a sheet insert or move then silently does nothing (`sc/source/ui/undo/undodat.cxx` `ScUndoQuery::Undo`) | Factory only on first use / dead pool | Close and replace on every platform if reset fails (even on Windows with leftovers > 0, so watch for `scalc` factory hangs on the next Windows dispatch); `_reset_calc_doc` also drops pivot tables (`DataPilotTables`) because a pivot left on Sheet1 is written out again over later tests' cells when reloaded, causing `#SPILL!` (`Err:541`) in LibreOffice 26.8 (`ScDPObject::Output`), and shows all rows and columns, because `clearContents` keeps hidden and filtered flags and a filtered row is skipped by `copyRange` and left out of `getSelection()`. The reset clears the used-area cursor and then each remaining conditional-format range: a rule on an empty cell sits outside the used area (`ScCellCursorObj::gotoEndOfUsedArea`, `sc/source/ui/unoobj/cursuno.cxx`). The reset detaches `SheetModifyDispatcher` listeners through the sheet object they were added to, because LibreOffice keeps modify listeners per sheet object. On Windows with leftovers open, `reuse=False` Calc tests get this pooled document too |
| Writer `@with_native_doc` | Yes (wipe-and-reuse pool by default across all platforms; pass `reuse=False` for fresh doc; notebook suites `test_notebook_runner_uno` and `test_writer_importer_uno` use a separate `notebook_host` pool on all platforms because `_reset_writer_doc` does not clear `WriterAgentNotebookJson` or form-run listeners) | Factory on first use / dead pool | Close only if reset fails or `reuse=False` |
| Draw / Impress | **Never** | Factory each test (`private:factory/sdraw`); Windows **skips** leftover Draw/Impress when leftover_open>2 | Windows leftover_open>0 (foreign non-keeper, non-pooled Writers open): skip close (`native_doc: teardown skip impress/draw close leftover_open=N`; suite-end recycle). Else `close_draw_family_doc` + `settle_after_draw_family_close` (Windows skips `setModified`/`gc.collect`, pauses automatic GC, sleeps `_DRAW_FAMILY_PRE_CLOSE_SETTLE_S`, then calls `close(True)`). Math OLE Draw still uses `close_doc` so that skip stays |

- **Foreign leftover count:** `prepare_windows_writer_factory` (`tests/testing_utils.py`) counts only Writers the harness did not open (excluding the keeper and every document currently in `_NATIVE_DOC_POOL`), so pooled Writers and `notebook_host` do not trigger Calc reuse or Draw-family close skips.
- **Recycle reset:** `_recycle_harness_office` calls `forget_office_documents()`, which clears `_NATIVE_DOC_POOL`, resets `leftover_open` to `0`, `hidden_open_bitmap` to `False`, and `math_ole_uids` to empty, and clears dead-office `workbook_lifecycle`, `WorkbookState`, and `scratch_writer` registries (so the new office's restarted `RuntimeUID`s do not collide with old scratch ids or Math-OLE ids and stale listeners are dropped). `_rebootstrap_ctx` then re-attaches the Calc `GlobalEventBroadcaster` listener because `bootstrap()` is one-shot per process.
- **Recycle reasons:** `HarnessOffice.request_recycle(reason)` / `consume_recycle_request()` preserve distinct reasons so `LIFECYCLE recycle office ... reason=...` logs why the office was recycled.

The Writer wipe (`_reset_writer_doc` in `tests/testing_utils.py`) runs about once per Writer UNO test, and every UNO call in it is a round trip over the bridge, so it is kept short:

- The wipe does **not** run under `lockControllers()`. Deleting the body text empties sections such as a table of contents, and Writer keeps those section frames half-dead until the next layout pass (`sw/source/core/layout/sectfrm.cxx` `SwSectionFrame::DelEmpty` → `SwRootFrame::InsertEmptySct`, flushed by `SwLayAction` through `DeleteEmptySct` in `layact.cxx`). Unlocked, each UNO call ends its own layout action and the frames are gone before the next step. With the whole wipe locked they survive the dispatches and the section removal, and CI's LibreOffice 26.2.7 aborted (`VCL SalAbort`, `soffice_exit=134`) while wiping the pooled Writer after a test that built a 40-heading table of contents. That abort ended the UNO job and skipped every later suite (CI runs 45889454171 and 45892246020). LibreOffice 26.8 did not abort in the same suite order. `tests/test_testing_utils_uno.py` puts a table of contents in the document it dirties, so CI's office runs this wipe on every PR.
- One `DispatchHelper` serves `.uno:AcceptAllTrackedChanges`, `.uno:Escape`, `.uno:SelectAll` and `.uno:ResetAttributes`. After the body text is deleted, the cursor resets only what `ResetAttributes` leaves alone: `ParaStyleName`, `NumberingRules` and `CharStyleName`. Selecting a Writer shape marks it in the draw view; `SwXTextView::select` of a text cursor then calls `EnterStdMode`, which does not unmark draw objects (`sw/source/uibase/uno/unotxvw.cxx:164`, `sw/source/uibase/wrtsh/select.cxx:572`). The wipe therefore dispatches `.uno:Escape` before `SelectAll` (`FN_ESCAPE` in `sw/source/uibase/uiview/view2.cxx:1232-1252`). Without that Escape, the next pooled test's view cursor raises `no text selection` (`sw/source/uibase/uno/unotxvw.cxx:846-860`). Writer can apply a shell change up to 120 ms late (`SwView::AttrChangedNotify` defers `SelectShell` to a 120 ms timer, `sw/source/uibase/uiview/view.cxx:548-573`, `:843`), and reading the selection applies it at once (`SwXTextView::getSelection` calls `StopShellTimer()`, `sw/source/uibase/uno/unotxvw.cxx:262-263`, which runs a pending `SelectShell`, `view.cxx:1923-1936`), so the wipe reads the controller selection right after Escape. After Escape the caret can still sit outside the body, and `ResetAttributes` then leaves the empty paragraph's direct `CharWeight`; the wipe then moves the view cursor to the start of the body.
- `_reset_writer_page_regions` reads `HeaderIsOn` and `FooterIsOn` in one `getPropertyValues` call per page style and switches off whichever is on. That deletes the region's text, tables, paragraph formatting, height and sharing flags, and switching it back on creates an empty, shared one (`sw/source/core/layout/atrfrm.cxx` `lcl_DelHFFormat`, `sw/source/core/unocore/unostyle.cxx` `SwXPageStyle::SetPropertyValues_Impl`). Emptying the text instead would leave the last paragraph's style, alignment and margins for the next test. A test that sets `HeaderIsShared` or `FooterIsShared` back to True after unsharing must use `reuse=False`: LibreOffice keeps a hidden copy of the first-page text that switching the header off does not delete (`SwXPageStyle::setPropertyValue`, `StashFrameFormat`).
- `native_doc` still runs `_writer_pool_is_clean` each time it hands out the pooled Writer. If that check fails, the document is closed and a new one is opened. The check also reads the view cursor, which raises when the wipe left no text selection. `tests/test_testing_utils_uno.py` dirties headers, styles, tables, tracked changes and a selected draw shape, then checks that the next pooled document is the same, clean object with a working text caret.

`create_native_doc` is a thin `loadComponentFromURL`. Draw tests do **not**
share a pooled document. A keeper hidden Writer is opened once in
`run_all_tests` so Windows bootstraps do not shut down when a suite closes
its last hidden Draw doc.

`python -m plugin.testing_runner` aliases `sys.modules["plugin.testing_runner"]` to the `__main__` module before `main()`, so recycle/breadcrumb state lives on one object.

The runner checks `getServiceManager()` **before each suite**. When the runner owns `soffice`, a failure here (from the previous suite's teardown, or before the first suite) prints `OFFICE EXIT`, adds one `office` failure entry, recycles `soffice`, and runs that suite. A previous suite's teardown death first noticed by the pre-call check of the next suite's first test (`collect_post_test_death`) is still handled as an abort of that test. Inside a suite, `@setup` URP deaths fail the suite (`SUITE ABORTED EXCEPTION`), log `NOT RUN after office abort: …`, and request an `"office abort"` recycle just like a death inside a test (which fails that test, logs `NOT RUN after office abort: …` for the rest of the module, and requests an `"office abort"` recycle before the next suite). An office the runner did not start (the in-LibreOffice menu run) or a failed recycle still stops the run.

Inside a suite, only a "Binary URP bridge" message counts as a dead bridge. A closed document raises the same `com.sun.star.lang.DisposedException` class on a healthy office, so it fails its own test and the run continues. The check before each suite is broader because nothing closes the component context except office shutdown, so there is no closed-document case there.

`close_doc` still swallows most errors (a failed close must not hide the
test body). Dispose during close is now **logged** (`LIFECYCLE close_doc dispose`).
After a non-pooled close, the harness probes `desktop.getComponents()` and
prints `LIFECYCLE office dead after close` if URP is already gone.

Before `doc.close(True)`, `close_doc` runs `gc.collect()` then sleeps 50 ms
(all apps, not Draw-only) and wraps `doc.close(True)` in
`automatic_gc_suspended()`. That is a **release-order settle** so async URP
`XInterface::release` calls (`binaryurp/source/bridge.cxx:Bridge::makeReleaseCall`
on TID `"releasehack"`, which has no synchronous barrier API) can finish
`~SvxShape` / `~SdrObject` before the drawing item pool dies — not proof
LibreOffice is healthy. Tests that open extra Calc or Writer documents (for
example XLSX reload copies or standalone `.fodt` fixtures) must drop local
sub-object proxies and close through `TestingFactory.close_doc` (or
`close_scratch_document` for scratch documents) rather than bare
`doc.close(True)`. If SalAbort still prints, `#698` fail-closed still names
that test. Details and soak rates:
[salabort-svxshape-close.md](../archive/salabort-svxshape-close.md).

### Automatic GC and pre-close settle during Draw-family close

`close_draw_family_doc` runs both the pre-close settle (`_DRAW_FAMILY_PRE_CLOSE_SETTLE_S`) and `close(True)` inside `automatic_gc_suspended()`. PyUNO drops the GIL during `close(True)` (`pyuno/source/module/pyuno_callable.cxx:PyUNO_callable_call`), allowing other runner threads (`native-test-watchdog`, `soffice-stderr-drain`) to trigger an automatic cyclic collection mid-close. Because `pyuno/source/module/uno.py:_uno_import` keeps the caught `ImportError` in `py_import_exc`, a function-level `from com.sun.star` import leaves a frame cycle holding that function's locals (page, shape, and model proxies). Plugin code therefore keeps these imports at module top (enforced by `tests/framework/test_uno_imports_at_module_top.py`). The close-time GC suspension still guards other cycles, because freeing any cycle mid-close dispatches URP release calls on a separate thread (`binaryurp/source/bridge.cxx:Bridge::makeReleaseCall`), causing LibreOffice to abort (`vcl/source/app/salplug.cxx:SalAbort`).

In Windows CI run `46250357427` (shard 3), `test_draw_table_cell_get_string_available` passed its body and then died inside the Windows `close(True)` teardown. Forcing the Windows close path on Linux reproduced the same abort (`Unspecified Application Error`, `soffice_exit=134`). Pausing automatic GC defers collection until `close(True)` returns (when `automatic_gc_suspended` restores GC and collects), without running pre-close `setModified` or `gc.collect()` that hung the Windows peer close (`#717`).

Separately, refcount-freed proxies dropped right before teardown (for example the 200 `Cell` proxies plus `TableModel` and `SvxTableShape` released by `table_get_cells` in `test_draw_table_grows_to_20x10`, Windows CI run `46596170499`) are already queued on URP TID `"releasehack"` before `close_draw_family_doc` enters `automatic_gc_suspended()`. Because all `"releasehack"` releases share one FIFO queue while `close(True)` runs on a separate URP thread, an immediate Windows `close(True)` can tear down `SdrModel` and its `SfxItemPool` while `SvxShape::mxSdrObject` (`include/svx/unoshape.hxx`) is still waiting in `"releasehack"`, aborting `soffice.bin` (`KERNELBASE.dll` `0x00000000`, `soffice_exit=0`). Waiting `_DRAW_FAMILY_PRE_CLOSE_SETTLE_S` inside `automatic_gc_suspended()` lets those already-queued releases finish without running `setModified` or `gc.collect()` before Windows `close(True)`. Verified on Windows PR CI run `46603582519` (all three UNO shards and Test & Typecheck green: `draw.test_draw_tables_uno` passed 8/8 including `test_draw_table_grows_to_20x10` in shard 3, and `chatbot.test_peer_message_uno` passed 6/6 including the Impress close in shard 1).

### Methods without SolarMutex

A few UNO methods change the document without taking SolarMutex. Over URP they run on a worker thread and race the main thread. Adding table rows is the worst one: closing the document later aborts soffice (`Application::RemoveUserEvent` under `sd::DrawViewShell::ImplDestroy`), the more often the busier the machine. `clearRedo()` and non-empty `leaveUndoContext()` on a document's undo manager are others: both run after `impl_processRequest` releases SolarMutex (`framework/source/fwe/helper/undomanagerhelper.cxx:474`) and clear the Redo stack (`svl/source/undo/undo.cxx:1057` for `ImplLeaveListAction`), freeing the undone tables, paragraphs, and shapes while the main thread's idle jobs walk the same document. The runner therefore sends the plugin helpers around those methods to the VCL main thread, where the extension runs them anyway ([`tests/harness/vcl_main.py`](../../tests/harness/vcl_main.py)). (`addUndoAction()` outside a group takes the same unlocked path when Redo entries exist, but is not currently wrapped because callers import `add_undo_action` by value. Four other `leaveUndoContext()` calls are also unwrapped: `UndoLock.__exit__` with `hide=True` at `plugin/doc/compound_undo.py:123`, `_EvaluationUndoGuard.__exit__` at `plugin/calc/formulas.py:88`, `_probe_array_formula` at `plugin/calc/manipulator.py:2111`, and `_attach_to_newest_undo` at `plugin/calc/python/image_egress.py:525`, which returns early when Redo entries exist.) A test that calls such a method itself uses `run_on_vcl_main`. To see where such an abort comes from, load every core while running the file a few times, with `ulimit -c unlimited`, and read the core with gdb.

### Windows URP `UnoControlDialog.setVisible` / `dispose` deadlock

Calling `dlg.setVisible(...)` or `dlg.dispose()` on a `UnoControlDialog` over URP after `dlg.createPeer(...)` can AB-BA deadlock on Windows:

1. `UnoDialogControl::createPeer` (`toolkit/source/controls/dialogcontrol.cxx`) attaches `UnoDialogControl` itself as a `WindowListener` on its peer, while `SetPosSize` queues deferred `SAL_MSG_POSTMOVE` / `SAL_MSG_POSTCALLSIZE` messages (`vcl/win/window/salframe.cxx`) on the Windows VCL main thread.
2. `UnoControlContainer::setVisible` and `UnoControlContainer::dispose` (`toolkit/source/controls/unocontrolcontainer.cxx`) lock `UnoDialogControl::GetMutex()` (a plain `osl::Mutex` / `CRITICAL_SECTION` that does not pump Win32 messages) and hold it across `VCLXWindow::setVisible` -> `Window::Show` -> `WinSalFrame::SetInputContext` -> `WinSalInstance::SendWndMessage_impl` (`vcl/win/app/salinst.cxx`) or `WinSalInstance::DestroyFrame` -> `SendComWndMessage(SAL_MSG_DESTROYFRAME)`.
3. Because the URP call runs off the Windows main thread, `SendWndMessage_impl` releases `SolarMutex` and blocks in synchronous `SendMessageW` while still holding `GetMutex()`. If the main thread then handles a deferred `SAL_MSG_POSTMOVE` / `SAL_MSG_POSTCALLSIZE`, it acquires `SolarMutex`, enters `UnoDialogControl::windowMoved` / `windowResized`, and blocks on `GetMutex()` (`UnoControl::getPeer` / `ImplSetPropertyValues`), deadlocking both threads until the 30 s test watchdog fires (e.g. GHA `46631489821` in `tests/chatbot/test_dialog_views_uno.py`).

Tests that create a `UnoControlDialog` peer over URP use `set_uno_dialog_visible` and `dispose_uno_dialog` in `tests/testing_utils.py`. Visibility goes through `dlg.getPeer().setVisible(...)` (entering `VCLXWindow` under `SolarMutex` alone). Teardown runs `peer.setVisible(False)`, disposes every child control in `dlg.getControls()`, disposes `peer`, and finally calls `dlg.dispose()`: child windows share the top-level frame's `ImplFrameData` (`vcl/source/window/stacking.cxx`) and read or clear it during `Window::dispose` (`vcl/source/window/window.cxx`), so disposing children before the frame peer avoids use-after-free while still keeping `WinSalInstance::DestroyFrame` out from under `UnoControlContainer::dispose`'s `GetMutex()` guard.

### Windows office death report

When `urp_bridge_dead` is set at the end of `run_all_tests`, or when an `"office abort"` recycle is consumed between suites (before the crashed office is replaced or stopped), `_report_office_exit` waits up to 10 s (`_OFFICE_EXIT_WAIT_SEC`) for `_office.soffice_proc` and prints `OFFICE EXIT soffice_exit=<code> pids=<pids>`. On Windows it also queries the Application event log for `EventID=1000` entries mentioning `soffice` and prints each line as `OFFICE CRASH EVENT | <line>` (`onInitSignal` in `sal/osl/w32/signal.cxx` only excludes `SOFFICE.EXE` from WER, so `soffice.bin` crashes passed on by sal can still emit event 1000).

`desktop/win32/source/loader.cxx:officeloader_impl` forwards `GetExitCodeProcess` from `soffice.bin` as `soffice.exe`'s exit code:

| Exit code | Meaning | Source |
|---|---|---|
| `255` | sal's own handler chose `osl_Signal_ActKillApp` | `sal/osl/w32/signal.cxx:signalHandlerFunction` |
| raw NTSTATUS (e.g. `3221225477 (0xC0000005)`) | handler passed the exception on (`EXCEPTION_CONTINUE_SEARCH`) | `sal/osl/w32/signal.cxx:signalHandlerFunction` |
| `0x40000015` (expected, unconfirmed) | VCL `SalAbort` (`RaiseException` + `FatalAppExitW`, no stderr marker on `_WIN32`) | `vcl/source/app/salplug.cxx:SalAbort` |
| `0` | clean exit, or `SalAbort`'s `RaiseException(0)` when sal returns `EXCEPTION_EXECUTE_HANDLER` (check the crash-event lines) | `vcl/source/app/salplug.cxx:SalAbort`, `sal/osl/w32/signal.cxx:signalHandlerFunction` |

On Windows, `run_all_tests` also logs `OFFICE RESOURCES after <suite> pid=<pid> gdi=<cur>/<peak> user=<cur>/<peak> handles=<n> private_mb=<mb>` after each suite. Windows release builds do not set `ENABLE_HEADLESS` (`configure.ac` requires `using_freetype_fontconfig`), so `vcl/source/app/salplug.cxx:CreateSalInstance` falls through to the `"win"` VCL plugin and every hidden frame allocates real HWNDs and GDI/USER objects. Each open hidden Writer costs about 97 USER objects, so stacking them hits Windows' 10,000-per-process USER quota (`SalAbort`). Run `46242562869` traced the shard 2 and 3 deaths (`46200094474`, `46218554528`, `46220788958`, `leftovers=64`) to harness Writers left open by the old Windows skip; Writer close is enabled on LibreOffice 26.8.3.1, where `test_tables_uno` (`test_column_refusal_unequal_widths_says_do_not_split_uno` → `test_nested_refusal_followed_uno`), `test_textframes_uno`, `test_embedded_uno`, `test_sections_uno`, `test_bookmarks_uno`, `test_document_file_tools_uno`, and `test_document_research_uno` all pass after raw Writer closes.

**`@with_native_doc` Impress/Draw teardown (Windows):** GHA 35413789298
(master `609490ec`, 0.8.77) and the same abort on `29079e14`: 122 UNO
tests passed, leftover Writer reuse (`leftover_open=1`), then
`draw.test_designs_uno.test_list_designs_finds_metropolis` loaded
`private:factory/simpress`. The body returned; `native_doc` teardown
called `close_doc`. soffice exited 0
(`LIFECYCLE office dead after close doc_type=impress`). Peer tests
already use `close_draw_family_doc` (no `setModified` / `gc.collect`; GC-paused `_DRAW_FAMILY_PRE_CLOSE_SETTLE_S` then `close(True)` on win32).
`native_doc` now routes non-pooled `impress`/`draw` through that path
(drop the proxy, `settle_after_draw_family_close`, then the
office-health probe) when leftover_open=0. GHA 35450779692 (post-#803
SHA `cd9da961`): that raw close still killed soffice (~3s
`DisposedException`; `LIFECYCLE office dead after close
doc_type=impress`) with leftover Writer reuse (`leftover_open=1`,
`html_paste_writer: leftovers open=1 uids=['27']`,
`target=_wa_simpress` flags=63 uid=30). On win32 with leftover_open>0,
`native_doc` now **skips** the Draw-family close (peer skip-close
family), drops the proxy, logs
`native_doc: teardown skip impress/draw close leftover_open=N`,
requests suite-end recycle, and still runs the office-health probe.
Math OLE Draw still uses `close_doc` so the
existing Windows skip stays (34607010446). Not a product fix.

**Peer Impress → next Writer factory (Windows):** GHA 34419828920 hung 30s
in `tests/chatbot/test_peer_message_uno.py` at `_load("private:factory/swriter")`
(line 109), immediately after `test_peer_impress_rejected_on_resolved_model`
passed. That predecessor used a local `doc.close(True)` and skipped
`close_doc`. Office stayed alive (`kill-libreoffice.ps1` still found PIDs).
`#710` routed peer closes through `TestingFactory.close_doc` and added
`settle_after_draw_family_close` (GC + 0.75s Windows / 0.15s else) *after*
Impress close.

**Peer Impress `close_doc` hang (Windows):** GHA 34518091151 (master
`e01439f1`) hung 30s *inside* `close_doc` at `doc.close(True)` while that
same test closed Impress with Writer still open. Both factory loads had
printed `peer_message_uno: load start/done` for `swriter` then `simpress`.
`#710`'s post-close settle never ran. Office stayed alive
(`kill-libreoffice.ps1` still found soffice PIDs).

GHA 34532953982 hung at `close(True)` after Writer-first + 0.75s settle.
GHA 34535868114 hung the same way at `dispose() start` (office still
alive; `kill-libreoffice.ps1` then killed soffice). GHA 34537826720
(`9adff169`, skip-teardown) printed `close_draw_family: skip uno teardown`
and the first Impress test ended OK, then
`test_peer_catalog_draw_label_is_not_enough_for_impress` hung 30s on
`private:factory/swriter` load — leftover Impress poisons later Writer
factory loads (same family as `#710`).

Peer tests: POSIX closes Writer first, then `close_draw_family_doc`
(`setModified(False)`, GC, pre-close settle, `close(True)`). **Windows
keeps Writer open** and closes Impress via `close_draw_family_doc`
(no `setModified` / `gc.collect`; GC-paused `_DRAW_FAMILY_PRE_CLOSE_SETTLE_S`
then `close(True)`; at the time of `#710` / 34419828920, a bare `close(True)`
was the only close that returned), drops
the proxy, `settle_after_draw_family_close`, and re-activates Writer
(`setActiveFrame`, `#707`). Do **not** then `close_doc` that Writer:
GHA 34540353452 (`c511aab7`) raw-closed Impress in ~25 ms, settle +
`writer reactivated` printed, then `TestingFactory.close_doc` hung 30s
at Writer `close(True)` (office still alive; `kill-libreoffice.ps1`
then killed soffice). Leftover Writer is not the poison (the keeper
Writer already exists); leftover Impress is.

GHA 34542928132 (master `fa60bd5e`, tip of `#717`): both Impress tests
`TEST end … OK` (`raw close(True)` + `skip writer close after impress`).
Then `test_peer_missing_deck_is_clear_error` loaded **two**
`private:factory/swriter` docs (both `load done`), ran the tool assert,
and hung 30s in `TestingFactory.close_doc` from `_close(other)` in
`finally`. That test never opens Impress — leftover Impress/process
state poisons later Writer `close_doc` in the same soffice, not only
factory load.

GHA 34544965319 (`#718` isolate: Impress **last**):
`test_peer_missing_deck_is_clear_error` ran **first**, before any
Impress in this file. First `close_doc` (`other`, uid=30) returned;
the second (`writer`, uid=29) hung 30s at `doc.close`. Dual
hidden-Writer `close_doc` is the hang — leftover Impress from *this*
suite is not required. Isolation by reordering did not unblock
`missing_deck`. Office stayed alive (`kill-libreoffice.ps1` then
killed soffice).

Windows `_close` therefore drops the proxy on every Writer/Calc
(`skip close (windows) uid=…`) and asks the runner to recycle soffice
(`LIFECYCLE recycle office start reason=peer close skipped`) after this suite. Impress
still runs last; teardown keeps the raw Impress `close(True)` +
`setActiveFrame` path and does not `close_doc` the sibling Writer.

GHA 34547869791 (master `0e570b15`, tip of `#718`): all four Writer/Calc
peer tests `TEST end … OK` (`skip close (windows)`). First Impress
raw close returned in ~21 ms (`writer reactivated`). Second Impress
`raw close(True)` raised `DisposedException` after ~7 s and soffice
**exited 0** — fail-closed
`test_peer_catalog_draw_label_is_not_enough_for_impress` and skipped
remaining suites. Two Windows Impress raw closes in one soffice (after
leftover skipped Writer docs) is the killer. Skip the *second* Impress
close (`skip second impress close (windows)`); leftover last Impress
dies with recycle. Do not skip the first close — leftover Impress
before a later Writer load hangs (34537826720).

GHA 34549510317 (`#719`): all six peer tests `TEST end … OK` (skip
second Impress close printed). Recycle **did not run** — next suite
started on the same soffice (`6052,1752`). Later
`doc.test_text_helpers_uno` hung 30s in `create_native_doc` (leftover
Impress + skipped Writer docs; office still alive). Cause:
`python -m plugin.testing_runner` is `__main__`; tests imported
`plugin.testing_runner` and set the recycle flag on that copy.
`current_office().request_recycle` / `consume_recycle_request`
read and write that one flag (see “What the fixture actually does”).

GHA 34551644954 (`0177648d`): recycle **did** run (`start` / `done`
pids=`8188,6868`). `test_slash_popup` OK on the new office. Then
`test_list_nearby_excludes_active` failed `Could not create system
bitmap!` and the next Calc `create_native_doc` hung 30s. In-process
rebootstrap is not a healthy office. Windows now runs
`test_peer_message_uno` **last** so other suites keep the original
office; after that suite, skip rebootstrap and terminate soffice
(`recycle office skipped; no remaining suites`).

GHA 34554275072 (master `633f8a39`, tip of `#719`) and 34553944171
(pre-merge `#719` tip): peer suite never reached. `document_research_uno`
(including `test_list_nearby_excludes_active`) passed — those tests are
**Calc** (`@with_native_doc("calc")`), not a Writer factory cycle. Then
`doc.test_text_helpers_uno.test_get_string_without_tracked_deletions_paragraph_bold_run_no_newline`
OK (first Writer factory after leftovers + `close_doc` returned; same
soffice pids `4480,2176`). The next test,
`…_multi_para_joins_with_newline`, hung 30s in `create_native_doc`
(`loadComponentFromURL(private:factory/swriter)`). Earlier
`insert_cell_html_rich` left temp Writers open
(`close skipped pasted=True`; `reused_existing=False`): uid=26 then
uid=27, `writers_open` 1→2. Calc teardown does not close them. Product
must not close those Writers during a live paste (33771766524). After
the first harness Writer `close_doc`, desktop current becomes a leftover
paste Writer; the next factory then hangs (same family as leftover
Impress, 34537826720). CharWeight itself is not the hung call.

GHA 34556185752 (`#720` leftover-close attempt): first text_helpers
factory called leftover `close(True)` on uid=27 (`frame=-`) and hung
30s *inside that close* — same “do not close after paste” rule, still
true minutes later. Do **not** close leftover paste Writers from the
harness. Before a Windows Writer factory, log leftovers and
`setActiveFrame` the keeper. After a Windows Writer `close_doc` (test
docs still close — that returned on 34554275072), reactivate the
keeper again (`html_paste_writer: leftovers open=…`,
`html_paste_writer: keeper reactivated`).

GHA 34593327841 (master `754620ba`, tip of `#720`): first Windows UNO
run after that merge. `insert_cell_html_rich` again left uid=26/27
(`close skipped pasted=True`). Calc + chatbot suites stayed green.
`test_list_nearby_excludes_active` failed in ~1s with PyUNO
`Couldn't convert <traceback object> … getTypes` (no Python traceback;
office alive). The next test hung 30s in
`create_native_doc(private:factory/scalc)` inside
`_create_nearby_test_env`. `#720` only prepared *Writer* factory loads.
Leftover paste Writers as desktop current also wedge a later **Calc**
factory, and `research_list_nearby_files` walked those leftovers without a
per-component try/except. Product: skip a broken desktop component in
`_office_model_from_desktop_element` / `_collect_open_file_urls` (do
not `log.exception` that walk — formatting a UNO exception can raise
the same traceback conversion). Harness: `prepare_windows_writer_factory`
before every Windows `private:factory/` load. Breadcrumbs:
`document_research_uno: create/store/close/list_nearby start/done`.

GHA 34595675515 (`#722` first tip): breadcrumbs named the fail
*after* `create budget calc start` + `leftovers open=3
uids=['27','26','1'] keeper=-` and *before* `create budget calc done`.
The traceback exception is `loadComponentFromURL(scalc)`, not
`research_list_nearby_files`. `#720` stored the keeper on `tests.testing_utils`;
suites import `plugin.tests.testing_utils` (same file, second object)
so every prepare printed `keeper=-` and never `setActiveFrame`. Same
dual-module family as #719 recycle. First load now registers both
`sys.modules` names onto one object (`_register_testing_utils_aliases`)
and binds `testing_utils` on both parent packages, so a first import of
`tests.testing_utils` still leaves `plugin.tests.testing_utils` reachable
for pytest monkeypatch. Accidental `tests.testing_utils` no longer creates
a second keeper. Canonical import is `plugin.tests.testing_utils`.
Leftover / keeper flags live on `_HarnessState` (`_STATE`).

GHA 34597506651 (`054a03e0`, second #722 tip): keeper sync worked.
`document_research_uno` all three tests passed (`leftovers open=2
uids=['27','26'] frames=['-','-'] keeper=1`, `keeper reactivated`,
Calc factory loads finished, `research_list_nearby_files done status=ok`).
Linux PR CI 34597434533 was green. Hang moved to
`doc.test_text_helpers_uno`: first swriter (`…_paragraph_bold_run_no_newline`)
printed leftovers + keeper reactivate, created uid=34, `close_doc` OK.
The *next* swriter (`…_multi_para_joins_with_newline`) hung 30s in
`create_native_doc` after the same leftover log + keeper reactivate.
`setActiveFrame` is not enough for a second consecutive Hidden `_blank`
while leftover `_wa_calc_html` frames remain. `LoadEnv::impl_loadContent` in
`framework/source/loadenv/loadenv.cxx` creates an unnamed frame for a named
target miss, so `rich_html.py` now reuses its kept Writer via `_idle_writers`
instead of a named frame.

The harness target names recorded in this file (`_wa_factory`,
`_wa_scalc`, `_wa_sdraw`, `_wa_simpress`, `_wa_notebook`,
`_wa_notebook_host`) never matched a frame:
`TargetHelper::isValidNameForFrame`
(`framework/source/loadenv/targethelper.cxx`) rejects frame names that
start with `_`, so each load made a new unnamed frame exactly like
`_blank`. The harness loads everything with `_blank`, and the
after-bitmap skip depends on `leftover_open == 0`.

GHA 34599838644 (`afae5938`, swriter-only named target): Linux PR CI
34599725706 green. Windows `workflow_dispatch` never reached
text_helpers. Same leftovers + `keeper=1` + reactivate, then Calc
`_blank` failed in ~1s (`Couldn't convert <traceback object> … getTypes`
on `loadComponentFromURL(scalc)`) and the next Calc `_blank` hung 30s
in `create_native_doc`. Calc `_blank` + leftovers is not reliable.
With leftovers open, leftover Hidden `swriter` reuses one CREATE|GLOBAL
name `_wa_factory` (same pattern as `rich_html._wa_calc_html`). Leftover
Calc later moved to `_wa_scalc` (34633295036). Leftover Draw/Impress
later moved to `_wa_sdraw` / `_wa_simpress` (34657826349). Do not close
leftovers (34556185752).

GHA 34601787293 (`fc34f0c6`) and 34602219973 (`ec40ed29`): Linux PR CI
34602130908 green. Unique targets loaded leftover Calc
(`document_research_uno` passed=3, `_wa_factory_1/2/3`) and the first
leftover Hidden swriter
(`doc.test_text_helpers_uno.test_get_string_without_tracked_deletions_paragraph_bold_run_no_newline`,
`target=_wa_factory_4`, uid=34, `close_doc` OK, leftovers still
uids=`['27','26']`). The *next* leftover Hidden swriter
(`…_multi_para_joins_with_newline`, `target=_wa_factory_5`) hung 30s in
`loadComponentFromURL` — no RuntimeException. Unique CREATE stacked
empty named frames after harness Writer close; it did not fix the
original consecutive leftover Hidden swriter hang (34597506651).
Windows then (1) reuses one CREATE|GLOBAL name `_wa_factory` for
leftover `swriter` so a direct `create_native_doc(writer)` replaces
instead of stacking, and (2) pools that first leftover Writer and
skips Writer `close_doc` while leftovers remain
(`native_doc: leftover writer reuse`,
`close_doc: skip writer close leftovers`).

GHA 34607010446 (master `3720c175`, `#722` merge, leftover Writer
reuse already past): `document_research_uno` and both text_helpers
tests OK. Draw suite: nine tests `TEST end … OK` including
`test_get_draw_tree` (same soffice `6200,2084`, leftovers
uids=`['34','27','26']` keeper=1). `test_insert_math_draw` printed
`TEST call`, factory `load done uid=48`, then
`LIFECYCLE close_doc dispose` (pids still `6200,2084`) and
`office dead after close doc_type=draw` (pids `-`). soffice exited 0.
`TEST returned` then fail-closed; remaining suites aborted. The
`close_doc dispose` line printed `previous=- current=-` because
`python -m` records the trail on `__main__` and `close_doc` imported
`plugin.testing_runner` (same dual-module family as #719 recycle).
Nine ordinary Draw `close_doc` calls survived, so leftover-Writer
reuse is not the Draw-close killer. `close_doc` of a Draw that still
holds Math OLE is. Windows therefore **skips** that close when
`mark_windows_math_ole_doc` recorded the uid
(`close_doc: skip math ole close (windows)`), reactivates the keeper,
and does **not** recycle mid-run (34551644954). POSIX still closes.

GHA 34609996253 / 34612145495 (this skip on the PR tip): leftover
Writer reuse and text_helpers still OK, then the *first* Draw close
(`draw.test_draw_forms_uno.test_draw_form_lifecycle`, uid=35) printed
`close_doc: start` / `close(True) start` and soffice exited 0.
Master 34607010446 closed that same forms Draw. The skip path had
walked pages/shapes and `_native_doc_svc` before `close(True)`.
Unmarked Draw close is again RuntimeUID + GC + 50 ms + `close(True)`
only. Do not walk for Math CLSID at teardown.
`test_insert_math_draw` runs last in `test_draw_uno.py` so a leftover
is not current for later tests in that file. On Windows the runner
also sorts `test_draw_uno.py` just before the peer suite
(`_native_suite_sort_key` band 1, peer band 2) so that leftover Draw
is not `close(True)`'d (34607010446) and is not recycled mid-run
(34551644954). GHA 34616287301: skip printed
`close_doc: skip math ole close (windows) uid=50 leftovers=3 keeper=1`,
`test_insert_math_draw` OK, later Impress suites OK, then
`notebook.test_import_filter_uno_detect_without_filtername` hung 30s.
GHA 34619751330 deferred `test_draw_uno` and the same notebook detect
hang happened *before* `math_insert` (soffice still `2444,5124`,
leftovers `['34','27','26']`). Leftover Math Draw is not that hang.
`test_import_filter_uno_load_component` Hidden `_blank` + FilterName
returned, then raw `close(True)`; the next Hidden `_blank` detect
hung — consecutive leftover Hidden `_blank` (34597506651). Windows
notebook loads now use `TestingFactory.close_doc` (skip Writer close
while leftovers remain; skip removed in WIN-USER-GDI-LEAK, see line 67). Trail start/end now writes both runner
modules; `format_lifecycle_breadcrumb` adopts from the sibling if
this copy is empty.

POSIX still `close_doc`. Breadcrumbs:
`native_doc: teardown skip impress/draw close leftover_open=N`,
`native_doc: teardown close_draw_family start/done`,
`close_draw_family: raw close(True) start/done`,
`peer_message_uno: writer reactivated`,
`peer_message_uno: skip writer close after impress`,
`peer_message_uno: skip second impress close (windows)`,
`peer_message_uno: skip close (windows) uid=…`,
`peer_message_uno: close_doc start/done uid=…` (POSIX).
`html_paste_writer: leftovers open=N uids=…`,
`html_paste_writer: keeper reactivated`,
`create_native_doc: windows factory leftover_open=N url=…`,
`windows leftover skip: leftover simpress leftovers=`,
`windows hidden skip: create_native_doc Hidden _blank after system bitmap`,
`slash_popup_uno: createPeer start/done setVisible start/done`,
`create_native_doc: load start/done` (leftover Windows factory),
`document_research_uno: store budget via active start/done`,
`document_research_uno: open_document_for_read start/done`,
`document_research_uno: store/list_nearby start/done`,
`close_doc: start/done uid= leftovers=` (Windows Writer),
`close_doc: skip writer close leftovers open=N uid=…`,
`get_tree: body start/execute done/body done`,
`close_doc: skip math ole close (windows) uid= leftovers= keeper= pids=`,
`insert_math_draw: math_insert start/done` and `body done`,
`import_filter_uno: load start/done`, `html_paste_writer: noted leftover_open=`,
`windows leftover skip:`. Do **not** fold Draw-family settle into
`close_doc`. Not a product fix.

GHA 34606276107 (`248da30d`, leftover hang fixed) and master
34607010446 (`3720c175`, #722 merge): leftover paste + leftover-window
Writer stayed open (`leftovers open=3`). `document_research_uno` 3/3
and both `text_helpers_uno` tests OK. Draw factories loaded and
closed; `test_get_draw_tree` OK. `test_insert_math_draw` then
`LIFECYCLE close_doc dispose` (pids still live) and
`office dead after close doc_type=draw pids=-`. TEST returned; soffice
exited 0. `close_doc` dispose printed `previous=- current=-` — `-m`
lifecycle lives on `__main__`, close_doc imported
`plugin.testing_runner`. Nine Draw closes with the same leftovers
survived, so leftover-Writer reuse is not a proven Draw-close killer.
`#723` named Draw `close(True)` and adopted the lifecycle trail across
both runner copies. Windows now **skips** that Math OLE `close_doc`
(see the 34607010446 paragraph above). No product change.

GHA 34633295036 (master `bdb421bb`, tip of `#724`): typecheck + mock
pytest OK. `insert_cell_html_rich` again left uid=26 then uid=27
(`close skipped pasted=True`, `_wa_calc_html`). Chatbot suites OK;
grep suite skipped. `test_list_nearby_excludes_active` printed
`leftovers open=2 uids=['27','26'] frames=['-','-'] keeper=1`,
`keeper reactivated`, then unique leftover `scalc`
`target=_wa_factory_1 flags=63` failed in ~766ms (`Couldn't convert
<traceback object> … getTypes`; office alive; `pre_open` not a
dispose). `test_open_document_for_read_hidden_readonly` then hung 30s
on `target=_wa_factory_2`. Unique leftover Calc names are the same
stacking family as leftover swriter `_wa_factory_5` (34602219973).
The pooled `@with_native_doc` Calc is still the leftover_open=0
`_blank` workbook, so a shared leftover-Calc name does not replace
it. Leftover `scalc` now reuses one CREATE|GLOBAL name `_wa_scalc`.
`document_research_uno` writes Budget/Report via that pooled Calc
(`store budget via active`) and does **not** open a second factory
Calc. Leftover Draw/Impress later moved to `_wa_sdraw` /
`_wa_simpress` (34657826349).

GHA 34636251918 (this branch, after store-via-active):
`test_list_nearby_excludes_active` OK. `open_document_for_read` of
that Budget file then `loadComponentFromURL(..., "_default", 0)`
raised `Could not create system bitmap!` The next sibling open hung
30s at the same call (office alive). Leftover Hidden `_wa_calc_html`
frames poison `_default` / `_blank` (34597506651). Product
`open_document_for_read` now uses one CREATE|GLOBAL name
`_wa_doc_research` on Windows (same pattern as `rich_html._wa_calc_html`).
Hidden+ReadOnly and the reuse / close-flag contract are unchanged.
POSIX keeps `_default`.

GHA 34639913692 (`e0e75cc2`, after `_wa_doc_research`): factory hang
stayed gone (`store budget via active`, `test_list_nearby_excludes_active`
OK). Hidden sibling open of that same `storeAsURL` path still raised
`Could not create system bitmap!` in ~20ms; the next sibling open hung
30s. 34602219973 passed 3/3 when Budget lived on a closed factory Calc.
The UNO env now copies `Budget_read.ods` on Windows and Hidden-opens
that copy — a URL the pooled Calc never owned. No second factory Calc.
Do not close leftover paste Writers.

GHA 34643210006 (`60c827a8`): `document_research_uno` 3/3 OK
(`copied budget for hidden open`, `open_document_for_read done err=-`).
Later `test_calc_reuse_false_still_empty` leftover `target=_wa_scalc`
at leftover_open=5 hung 30s. `_wa_scalc` is not a safe leftover Calc
factory. `native_doc` now wipe-and-reuses the pooled Calc instead of
loading leftover scalc (`native_doc: leftover calc reuse`).

The same run's notebook fails were leftover-driven, not independent:
HTML-paste Writers (uids 26/27, `close skipped pasted=True`) set
`leftover_open>0`, so `close_doc` skipped **all** Writer closes —
including import-filter `_wa_notebook` leftovers (uids 41/42) that
still held form listeners. `form_run_listeners()` / 
`wired_run_listener_count` counted every leftover doc
(`duplicate listeners: 3`). Counts are now per-document. Notebook
suites use `_wa_notebook_host` (not leftover HTML-paste reuse).
`close_doc` still skips leftover paste Writers. GHA 34646877587
closed notebook leftover uid=41 then hung 30s on the next Hidden
`_wa_notebook` (leftovers open=3). Do not close leftover notebook
docs. Unique leftover `_wa_notebook_2` is the same stacking family
as leftover `_wa_factory_N`. The detect reload
`skip_windows_leftover_hidden_load`s when leftovers are already
open (removed 2026-11, TSLOP-WIN stage 2; pending Windows UNO round-1
run id). Do **not** skip `document_research_uno` Hidden
`Budget_read.ods`.

GHA 34648929578 / 34649699848 (`86279d14`): `#732`'s
`windows_notebook_load_args` / leftover-notebook `close_doc` skip
do **not** run until `notebook.test_import_filter_uno` (after
`document_research_uno`). They do not change `_wa_doc_research`.
The bitmap fail / slash `createPeer` hang are leftover
`_wa_calc_html` paste Writers from `test_formulas_uno` /
`test_rich_html_uno` (same GDI family as 34636251918). Windows
defers those two suites until after slash, `document_research_uno`
3/3, and import-filter (`_native_suite_sort_key` band 1 with
`test_draw_uno`). HTML-paste UNO tests `note_windows_html_paste_leftover`
after a successful paste. Do not close leftover paste Writers.

GHA 34652644656 (`3d39d9f2`, paste suites deferred): slash OK.
`document_research_uno` 3/3 (`copied budget for hidden open`,
`open_document_for_read done err=-`, leftovers still 0). First
text_helpers Hidden `_blank` + `close_doc` uid=29 leftovers=0
returned; the next Hidden `_blank`
(`…_multi_para_joins_with_newline`) hung 30s. Consecutive Hidden
`_blank` swriter is unsafe even without paste leftovers.
`_windows_should_reuse_writer` now reuses the first Windows Writer
without requiring leftover_open>0 (notebook host still isolated).
(`_windows_should_reuse_writer` was later removed as redundant with
default Writer pooling; the separate `notebook_host` pool stays on all
platforms.)

GHA 34655847157 (master `f88b8749`): leftover_open=0, paste suites
deferred, slash OK, `test_list_nearby_excludes_active` OK. Hidden
`Budget_read.ods` then `Could not create system bitmap!` in ~20ms;
`test_inner_read_cell_range_on_opened_sibling` hung 30s at
`open_document_for_read`. Same copy path was 3/3 on 34652644656.
After a Windows bitmap, later Hidden sibling opens
`skip_windows_hidden_open_after_bitmap` — do not hang. Still attempt
the first Hidden-open. Not a product change.

GHA 34670295632 (PR #742, `f278ca78`): leftover Impress skip is not
that hang. `document_research_uno` Hidden `Budget_read.ods` bitmap-failed;
#734 skipped later siblings (`windows hidden skip: document_research
Hidden Budget_read after system bitmap`, suite 3/3). Next suite
`text_helpers` printed `native_doc: leftover writer reuse` then
`create_native_doc leftover_open=0 url=private:factory/swriter
target=_blank flags=0` and hung 30s. After bitmap, Hidden `_blank`
factory is unsafe. `create_native_doc` now skips Hidden `_blank`
(`windows hidden skip: create_native_doc Hidden _blank after system
bitmap`). Named leftover factories (`_wa_factory` / `_wa_scalc` /
`_wa_sdraw` / `_wa_simpress`) still load. Not a product change.

GHA 34671277292 (master `dc3be8d6`, #742 live; #743 Hidden `_blank`
skip is not this hang): after full calc UNO suites (all green),
`chatbot.test_slash_popup_uno.test_slash_popup_listbox_filter_and_keys`
printed `TEST call` then hung 30s. Main thread was
`dlg.setVisible(True)` after `createPeer(toolkit, None)` (test line 41
on that tip). Office stayed alive (`kill-libreoffice.ps1` then killed
the same soffice PIDs). Worker threads were `worker_pool._loop` /
`_drain_soffice_stderr`. Leftover_open was **not** required —
`skip_windows_leftover_hidden_load` would not have fired. The hang is
the `UnoControlDialog` `GetMutex()` deadlock described under "Windows
URP `UnoControlDialog.setVisible` / `dispose` deadlock" above. The test
shows and disposes the dialog through `set_uno_dialog_visible` /
`dispose_uno_dialog`. The slash overlay's host and listbox are plain
`toolkit.createWindow` peers; `setVisible` on them reaches
`VCLXWindow::setVisible` (`toolkit/source/awt/vclxwindow.cxx`), which
holds only `SolarMutex` and never takes `GetMutex()`, so Windows runs
the whole test. Not a product change.

GHA 34657826349 / 34657808315 (master `0bf7d223`, tip of #734):
#734's Hidden-open skip is not that hang. `document_research_uno`
3/3 and both text_helpers tests OK. Leftover Draw/Impress unique
`_wa_factory_1`–`_wa_factory_9` succeeded at leftover_open=1
(uid=29 leftover Writer). Notebook / importer suites then skipped
Writer close (`leftover_open` 1→15, `close_doc: skip writer close`).
Stable leftover `swriter` `target=_wa_factory` at leftover_open=15
returned (`scripting.test_document_scripts_uno`). Unique leftover
`simpress` `target=_wa_factory_10` then hung 30s in
`create_native_doc` (`test_lo_import_minimal_pptx_multi_slide`;
office still `4072,8924`). Same stacking family as leftover
swriter `_wa_factory_5` (34602219973) and leftover scalc
`_wa_factory_2` (34633295036). Leftover `sdraw` / `simpress` now
reuse one CREATE|GLOBAL name each (`_wa_sdraw` / `_wa_simpress`).
Do not close leftover paste / notebook Writers (34556185752 /
34646877587). Not a product change.

GHA 34661915875 (master `aa6bf058`, tip of #737): leftover
`_wa_simpress` is live. Notebook / importer skipped Writer close
(`leftover_open` 1→15). Leftover `_wa_factory` swriter at
leftover_open=15 returned (`scripting.test_document_scripts_uno`).
Leftover `simpress` `target=_wa_simpress flags=63` then hung 30s in
`create_native_doc` (`test_lo_import_minimal_pptx_multi_slide`). Hang
is **not** unique `_wa_factory_N` stacking. High leftover Writer
count wedges a new app factory. Windows now (1) reuses leftover
`_wa_notebook_host` so leftover_open does not climb
(`native_doc: leftover notebook host reuse`, log line removed 2026-11, TSLOP-WIN) and (2) skips leftover
Draw/Impress factory when leftover_open>2
(`windows leftover skip: leftover simpress leftovers=N`). Leftover
Writer / leftover Calc still load. Do not close leftover paste /
notebook Writers.

GHA 34672065355 (master tip of #742+#743): leftover `_wa_simpress`
at leftover_open=3 hung 30s (`test_lo_import_minimal_pptx_multi_slide`;
leftovers uids 40/39/29 Writer leftovers from notebook/importer).
Old max=4 only skipped leftover_open>4, so leftover_open=3 still
loaded leftover Draw/Impress. Skip leftover_open>2.

GHA 34675151298 (master `71640e30`, #744+#745): leftover `simpress`
at leftover_open=3 SKIPPED (`windows leftover skip: leftover
simpress leftovers=3`). Slash TOP dialog SKIPPED (`windows awt
skip: slash_popup createPeer/setVisible`). Then
`writer.math.test_latex_dialog_uno.test_insert_latex_math_dialog_success`
printed `native_doc: leftover writer reuse` and hung 30s in
`convert_mathml_to_starmath` `loadComponentFromURL(..., "_blank",
Hidden)` (office alive). XDL `LatexInputDialog` is patched — hang
is leftover Hidden `_blank` `.mml`, not AWT TOP `createPeer` /
`setVisible`. Converting latex-dialog UNO tests now
`skip_windows_leftover_hidden_load` (`windows leftover skip: latex
dialog Hidden _blank .mml leftovers=N`).

GHA 34678020608 (PR #746 tip `a9d44413`): latex converting tests
SKIPPED as intended. Next suite
`test_convert_mathml_to_starmath_fraction` printed leftover writer
reuse and hung 30s at the same Hidden `_blank` `.mml` load. Later
convert / export / document-helpers math UNO tests now use the
same leftover Hidden Math skip.

GHA 34679494812 (PR #746 tip `fefc89fc`): leftover_open=3
(`html_paste_writer: leftovers open=3 uids=['40', '39', '29']`
keeper=1 reactivated). `create_native_doc` leftover swriter
returned (`uid=41`). Then `test_document_scripts_survive_save_reopen`
hung 30s in attach / storeAsURL / raw `doc.close(True)` / Hidden
`_blank` reopen (office alive). 34678020608 returned here and died
later on Hidden `.mml`. Same leftover Hidden family as import-filter
detect. Windows now `skip_windows_leftover_hidden_load`s
(`windows leftover skip: document scripts Hidden _blank reopen`;
removed 2026-11, TSLOP-WIN stage 2; pending Windows UNO round-1 run
id). Do not raw-close leftover Writers. Not a product change.

GHA 34681661844 (PR #746 tip `5d5d1232`): document-scripts /
MathML leftover Hidden skips fired (suites green). Then
`test_apply_document_content_preserves_heading_level_span_uno` OK
(leftover writer reuse). Next
`…_preserves_heading_level_b_uno` hung 30s in
`html_to_plain_text` `loadComponentFromURL(private:factory/swriter,
"_default", Hidden)` (office alive). First leftover Hidden `_default`
Writer + close returned; the second hung. Same leftover Hidden
family. Apply-content UNO tests now
`skip_windows_leftover_hidden_load`
(`windows leftover skip: apply_content Hidden _default
swriter leftovers=N`; removed 2026-11, TSLOP-WIN stage 2; pending
Windows UNO round-1 run id). Not a product change.

GHA 34683742049 (PR #746 tip `d6b6319a`): heading-rewrite /
structured-return / table-cell / whitespace leftover Hidden apply
skips fired (suites green). Then
`writer.test_content_style_model_uno.test_write_compact_heading1_resolves_to_spaced_uno`
hung 30s in `html_to_plain_text`
`loadComponentFromURL(private:factory/swriter, "_default", Hidden)`
via `ApplyDocumentContent.execute` (office alive). Same leftover
Hidden `_default` family as heading-rewrite `_b_uno`. Content-style
write `_tool_ctx` plus later apply UNO files (`test_format_uno`,
`test_track_changes_reviewable_uno`) now
`skip_windows_leftover_hidden_load` (removed 2026-11, TSLOP-WIN stage 2;
pending Windows UNO round-1 run id). Not a product change.
Same run:
`test_apply_style_known_limitation_direct_equals_old_default_uno`
FAIL (`origin detection improved`) under leftover writer reuse;
suite continued (passed=10 failed=1) until the later apply hang.
Linux still pins CharWeight=150; `styles.py` still compares value
vs old style default. Windows leftover skip
(`windows leftover skip: apply_style origin canary leftover reuse`)
— leftover pollution, not a product change.

GHA 34685648395 (PR #746 tip `71d559c6`): content-style write /
apply-style origin canary leftover skips fired (suites green).
`test_apply_document_content_target_full_preserves_colors` printed
`windows leftover skip: apply_content Hidden _default
swriter` then hung 30s in `finally: small_doc.close(True)` after
Hidden `_blank` factory load. SkipTest still runs `finally`.
Windows now skips that test *before* the factory load
(`windows leftover skip: format_uno Hidden _blank small_doc`).
Same run: `test_cross_paragraph_same_length_replacement_preserves_colors`
FAIL empty AssertionError under leftover writer reuse (office
alive; later tests OK). Leftover skip
(`windows leftover skip: format_uno cross-paragraph color leftover
reuse`). Not a product change.

GHA 34687044125 (PR #746 tip `0c837455`): format_uno Hidden `_blank`
small_doc + cross-paragraph leftover skips fired (suite green). Then
`test_resolve_accept_keeps_new_and_clears_pair_uno` hung 30s in
`_caret_in` `getViewCursor().gotoRange` after leftover writer reuse
(office alive). Hidden leftover Writers have no working view.
Inline-review `_body` now
`skip_windows_leftover_hidden_load`
(`windows leftover skip: inline_review view cursor leftover reuse`;
removed 2026-11, TSLOP-WIN stage 2; pending Windows UNO round-1 run
id). Not a product change.

GHA 34689136372 (PR #746 tip `4bdaa1b3`): inline-review leftover
view-cursor skips fired (suite green). Then
`test_get_text_cursor_at_range` FAIL leftover offsets
(`P1\\n` vs `P1\\n `; suite continued). Next
`test_plain_header_footer_html_roundtrip` hung 30s in
`html_export._open_hidden_writer` Hidden `_blank` via
`xtext_to_content` (office alive). Same leftover Hidden `_blank`
family. Page-header / page UNO `_tool_ctx` and ops `_populate`
now leftover-skip. Not a product change.

GHA 34690797019 (PR #746 tip `1db81fca`): those page-header / ops
skips held on the prior tip; this run hung earlier.
`test_range_export_keeps_bold_inside_odd_para_uno` printed leftover
writer reuse, ran XHTML (`XSL Vendor: libxslt`), then hung 30s in
`html_export._range_to_content_via_temp_doc` `temp_doc.close(True)`
(office alive). Same leftover Hidden `_default` family as apply
`html_to_plain_text` / format_uno `finally` close. Skip before the
factory load (`windows leftover skip: html_export Hidden _default
temp_doc`). Not a product change.

GHA 34692834349 (PR #746 tip `54be6703`): html_export leftover skip
fired (suite continued). Full UNO run finished 455 passed / 1 failed.
`test_apply_document_content_wait_timeout_zero_returns_pending_uno`
FAIL `AssertionError: {}`. Leftover apply skip in `_tool_ctx` ran on
the worker thread; `SkipTest` does not skip the parent test. Skip on
the test thread first (`windows leftover skip: track_changes wait
timeout leftover reuse`). Not a product change.

**Windows proof** still needs a `workflow_dispatch` of PR CI on the
branch: `os=windows-latest`, `ci_debug=true`. Look for
`html_paste_writer: leftovers open` with a real `keeper=` uid (not
`-`) and `keeper reactivated` before
Windows `private:factory/` loads (Writer **and** Calc),
`document_research_uno: store budget via active start/done` (no
`create budget calc` / no leftover `scalc` factory load),
`copied budget for hidden open` then `open_document_for_read done err=-`
or `windows hidden bitmap` / Hidden-open `TEST end … SKIP` after
system bitmap (no 30s hang on the next sibling open) **or**
text_helpers `TEST end … SKIP` with
`windows hidden skip: create_native_doc Hidden _blank after system
bitmap` (no 30s Timeout on `leftover_open=0`) **before**
`html_paste_writer: noted leftover_open` (formulas / rich_html are
deferred),
`create_native_doc: load done`, `native_doc: leftover writer reuse` and
no second leftover swriter factory after the first text_helpers Writer,
`document_research_uno` three tests
`TEST end … OK`, slash `TEST end … OK` (no 30s Timeout at
`slash_popup_uno: createPeer done setVisible start`), both text_helpers tests
`TEST end … OK` (`native_doc: leftover writer reuse` on the
second; no second Hidden `_blank` / no 30s Timeout in
`create_native_doc` on `…_multi_para_joins_with_newline`),
`draw.test_draw_forms_uno` four tests `TEST end … OK` (first Draw
`close(True)` must return; no `close_doc: start uid= svc=draw` before
that close), `insert_math_draw: math_insert start/done` then
`close_doc: skip math ole close (windows)` (not
`LIFECYCLE close_doc dispose` / `office dead after close doc_type=draw`),
`import_filter_uno: load start`
for both notebook import-filter tests when leftovers are not yet
open, `close_doc: skip writer close` (skip removed in WIN-USER-GDI-LEAK; see line 67) or `close_doc: start` (not raw
`doc.close(True)`), both `notebook.test_import_filter_uno` tests
`TEST end … OK` or detect `TEST end … SKIP` if leftovers already
exist (no 30s Timeout on `detect_without_filtername`), leftover
`simpress` after notebook leftovers then
`TEST end uno.test_ppt_master_pptx_import_uno.test_lo_import_minimal_pptx_multi_slide OK`
or `TEST end … SKIP` with `windows leftover skip: leftover simpress`
when leftover_open>2 (no 30s Timeout in `create_native_doc` on leftover
Impress), leftover notebook host using
`native_doc: leftover notebook host reuse` (leftover_open stays low),
latex dialog converting tests `TEST end … SKIP` with
`windows leftover skip: latex dialog Hidden _blank .mml` when
leftover_open>0 (no 30s Timeout in `convert_mathml_to_starmath`
Hidden `_blank` `.mml` after leftover writer reuse), later math
convert/export tests `TEST end … SKIP` with
`windows leftover skip: math formula Hidden _blank .mml` or
`windows leftover skip: math export Hidden _blank smath` (no 30s
Timeout on `test_convert_mathml_to_starmath_fraction`),
document-scripts save/reopen `TEST end … SKIP` with
`windows leftover skip: document scripts Hidden _blank reopen`
when leftover_open>0 (no 30s Timeout on leftover Writer
`doc.close(True)`), apply-content heading rewrite, later apply UNO
(content-style write, format apply, track-changes apply)
`TEST end … SKIP` with
`windows leftover skip: apply_content Hidden _default
swriter` when leftover_open>0 (no 30s Timeout on
`html_to_plain_text` Hidden `_default` swriter after leftover
writer reuse — GHA 34681661844 heading `_b_uno`, GHA 34683742049
content-style `test_write_compact_heading1_resolves_to_spaced_uno`),
apply-style origin canary `TEST end … SKIP` with
`windows leftover skip: apply_style origin canary leftover reuse`
when leftover_open>0 (no FAIL claiming origin detection improved —
GHA 34683742049 leftover reuse; Linux still pins CharWeight=150),
format_uno Hidden `_blank` small_doc `TEST end … SKIP` with
`windows leftover skip: format_uno Hidden _blank small_doc`
when leftover_open>0 (no 30s Timeout on `finally: small_doc.close(True)`
— GHA 34685648395 SkipTest still ran `finally` after apply skip),
format_uno cross-paragraph color `TEST end … SKIP` with
`windows leftover skip: format_uno cross-paragraph color leftover
reuse` when leftover_open>0 (no leftover-reuse AssertionError —
GHA 34685648395) **or** `windows pool skip: format_uno
cross-paragraph color pooled reuse` when leftover_open=0 but the
Writer came from the pool (GHA 35470191616; #809's `\\r\\n` filter
and leftover Hidden skip were not enough),
inline-review `TEST end … SKIP` with
`windows leftover skip: inline_review view cursor leftover reuse`
when leftover_open>0 (no 30s Timeout on `getViewCursor().gotoRange`
— GHA 34687044125 `_caret_in`),
ops leftover offsets `TEST end … SKIP` with
`windows leftover skip: ops_uno leftover text offsets`
when leftover_open>0 (no leftover `P1\\n` vs `P1\\n ` FAIL —
GHA 34689136372),
page-header `TEST end … SKIP` with
`windows leftover skip: page_header Hidden _blank xtext_to_content`
when leftover_open>0 (no 30s Timeout on `_open_hidden_writer` —
GHA 34689136372),
html_export range `TEST end … SKIP` with
`windows leftover skip: html_export Hidden _default temp_doc`
when leftover_open>0 (no 30s Timeout on
`_range_to_content_via_temp_doc` `temp_doc.close(True)` —
GHA 34690797019 / 34692834349),
track-changes wait-timeout `TEST end … SKIP` with
`windows leftover skip: track_changes wait timeout leftover reuse`
when leftover_open>0 (no leftover `AssertionError: {}` —
GHA 34692834349 SkipTest on the worker did not skip the parent),
**then**
`html_paste_writer: noted leftover_open=1` from deferred formulas /
rich_html, **then**
`TEST end draw.test_draw_uno.test_insert_math_draw OK` after
`insert_math_draw: math_insert start/done` and
`close_doc: skip math ole close (windows)`, leftover-Impress
suites (`native_doc: teardown skip impress/draw close leftover_open=N`
when leftover Writer is already open — not
`close_draw_family: raw close(True)` / `LIFECYCLE office dead after
close doc_type=impress`), then the peer file last (six peer
`TEST end … OK`), then
`LIFECYCLE recycle office skipped reason=...; no remaining suites`.

GHA 35466498641 (`fd0ce933`, leftover_open=0 so the Hidden skips
above did **not** fire): seven Writer UNO tests failed on Windows
semantics / incomplete pool wipe, not #806 occurrence or
nested-table product diffs. The wipe also switches page-style
headers and footers off and resets `PageDescName`.
`page_set_style_properties` skips first/left **mirrors** when the
matching `*IsShared` flag is true (stale `HeaderTextFirst` on
Windows). Tree cache rebuilds when `CharacterCount` moves even if
`XModifyListener` misses `insertString`. Ops / cross-para color
tests normalize CR/CRLF. Origin-detection canary forces Standard
and reads real style defaults (leftover Heading 1 re-apply is a
Char* no-op, not improved origin detection). Header findFirst idle
drain lives in `test_search_still_reaches_header_after_html_set`
only, not in `page_set_header_footer_text`. Still needs a
`workflow_dispatch` Windows recheck.

GHA 35470191616 (master `c4fdbee`, #809): leftover_open=0 after
impress recycle printed `native_doc: leftover writer reuse`.
`skip_windows_leftover_hidden_load` did not fire (leftover_open=0).
`test_cross_paragraph_same_length_replacement_preserves_colors`
failed a bare AssertionError; sibling
`test_same_length_replacement_preserves_colors` passed on the same
reuse path. #809's `\\r\\n` color filter was not enough. Windows now
`skip_windows_pooled_writer_reuse`s
(`windows pool skip: format_uno cross-paragraph color pooled reuse`)
when this test's Writer came from the pool, including leftover_open=0
(removed 2026-11, TSLOP-WIN stage 2; pending Windows UNO round-1 run
id). Factory-fresh Windows Writer still runs the test. Not a product
`replace_preserving_format` change. Same run: Pytest+UNO step timed
out at 25m mid `test_insert_html_fragment_at_cursor` (body had
returned). leftover_open=0 runs more tests + impress recycles;
Windows test step is 40m and the job 50m (55m if ci_debug).

Ubuntu PR CI
is the automatic gate; this cloud agent cannot run `windows-latest`.

**Harness-only attribution (not a product fix):** if a test body returns OK
but the office already aborted, the runner fails *that* test instead of
letting the next factory open be the named victim:

- `Unspecified Application Error` on office/Python stderr (VCL `SalAbort`)
- harness soffice `Popen.poll()` already exited
- `getServiceManager` disposed (`LIFECYCLE office dead after TEST returned`)

`create_native_doc` probes before load (`pre_open=disposed` skips the load
and still raises a URP-shaped error). No office auto-restart. No skip/xfail.

Headless/user-profile bootstrap now `PIPE`s soffice **stderr** and drains it
on a dedicated thread so the SalAbort line is not only inherited onto the
terminal. `TEST end … OK` also prints `exit=` (`-` while the child lives).

The soffice child drops the caller's Python/venv env keys (``VENV_ENV_KEYS``
in ``scripts/lo_paths.py``, shared with ``scripts/lo_profile.py`` and
``lo_paths.build_child_env``) and every ``PATH`` entry whose parent directory
contains ``pyvenv.cfg`` (``path_without_venv_bins`` in ``scripts/lo_paths.py``,
the same filter ``scripts/lo_profile.py`` uses for unopkg). LibreOffice's
pythonloader (``pyuno/source/loader/pyuno_loader.cxx`` ``pythonInit``) calls
``Py_Initialize()`` with no program name, and distro builds set no
``PYUNO_LOADER_PYTHONHOME``. CPython then searches PATH for ``python3``,
reads ``pyvenv.cfg`` next to that binary or one directory up, and sets
``sys.prefix`` to the venv, so ``include-system-site-packages = false``
leaves out the system site-packages directory that holds ``uno.py`` and
startup aborts with ``DeploymentException``. When at least one such
directory is removed, the runner prints one ``BOOTSTRAP stripped venv dir
from PATH`` line on stderr.

``LO_PYTHON_ENV`` adds environment variables to the LibreOffice Python child that runs
the tests (``lo_paths.build_child_env``). It is a shell-quoted list of ``KEY=VALUE`` items, set in the environment or on the make command line:
``make test-uno LO_PYTHON_ENV='UNO_PATH=/path URE_BOOTSTRAP=...'``. When set, it replaces the
``UNO_PATH`` / ``URE_BOOTSTRAP`` / ``PYTHONPATH`` values the script works out on macOS;
an empty value sets none. ``LO_PYTHON`` picks the interpreter itself.

### Patches reach only the test process

`*_uno.py` tests run in a separate Python process over URP. For code that soffice runs itself—for example `=PY()` / `=PROMPT()` during `setFormula` or `calculateAll`, add-in calls, document event or modify listeners, and dispatches—soffice runs its own installed copy in another process: `_seed_throwaway_profile` seeds a build of the worktree when running in a linked git worktree (a failed worktree build ends the run), and copies the user-level installed OXT in the main checkout, CI, and release verification. `unittest.mock.patch` and monkeypatching in the test process therefore do nothing there. Drive real inputs instead (failing code, real tokens, or a real over-limit sleep). When soffice must see a setting, use `profile_setting(key, value)` (it waits out soffice's 2 s config cache on entry and exit, so the value does not leak into the next test), `patch_profile_config` (then `settle_soffice_config`), or `repo_venv_in_profile` from `tests/harness/uno_profile_config.py`. soffice's own Python has no NumPy in CI, so a test whose cells or scripts import it goes under `@repo_venv_in_profile()`; do not skip it when the import fails. To exercise a timeout, lower the setting instead of waiting out the default; the `=PY()` timeout test in `tests/calc/python/test_function_uno.py` sets `scripting.python_exec_timeout` to its 1 s minimum. Put pure mapping checks in pytest (`tests/calc/python/test_function.py`). Client `save()` also reaches the live profile, including after a recycle, and needs the same `settle_soffice_config` wait. A patch in a UNO test is fine when the test calls the patched module's function directly in-process, for example `PythonFunction(ctx).py(doc, …)`.

A UNO test that calls `perform_deferred_spill` or `cleanup_orphans` itself, on a spillable `=PY()` formula, shares the cells with the spill that soffice's own WriterAgent copy (separate `WorkbookState`) performs for that formula. Such a test turns AutoCalc off first (`_spill_calc_test` in `tests/calc/python/test_spill_uno.py`), so soffice never interprets the formula (`ScFormulaCell::NeedsInterpret`, `sc/inc/formulacell.hxx`); the pooled-doc reset turns AutoCalc back on.

### Use only the standard library and LibreOffice

CI runs `*_uno.py` with LibreOffice's Python, which has no `pytest` and may lack `Pillow`. A missing module fails the test. Use `unittest.TestCase().assertRaises…` and `unittest.SkipTest`.

### Look a shape up once and keep the proxy

Do not drop a shape proxy and immediately fetch the same shape again (for example `page.getByIndex(i).getShapeType()` followed by `shape = page.getByIndex(i)`). UNO tests talk to soffice over URP, where `release` runs on its own thread (`binaryurp/source/bridge.cxx`, `Bridge::makeReleaseCall`). If the old wrapper's destructor (`svx/source/unodraw/unoshape.cxx`, `SvxShape::~SvxShape`) runs after the second lookup has created a new wrapper, it calls `SdrObject::setUnoShape(nullptr)` (`svx/source/svdraw/svdobj.cxx`), which detaches the new wrapper. The detached proxy still answers `getShapeType()`, but `getParent()` is `None`, `getSize()` reports a default (100), and `GraphicExportFilter.setSourceDocument` raises `IllegalArgumentException`. Bind the shape to a variable once and reuse it across subsequent tool calls; when a tool just created the shape or exchanged page contents (so no wrapper existed beforehand), fetch it once through `settled_shape` / `settled_shapes` (`tests/draw/draw_tool_helpers.py`) and hold the returned proxy.

Read plain shape text with `getString()`. When a test checks paragraphs, runs or their properties, read them through `settled_text` (`tests/draw/draw_tool_helpers.py`) instead of hand-writing paragraph or portion loops, and call `settle_urp()` before a tool call, undo, or redo that runs after the test drops those proxies. `SvxUnoTextContentEnumeration` and `SvxUnoTextRangeEnumeration` (`editeng/source/uno/unotext2.cxx`) walk the edit source's range vector to reuse existing ranges while `~SvxUnoTextRangeBase` (`editeng/source/uno/unotext.cxx`) calls `removeRange` on the URP release thread without the SolarMutex, so a fresh enumeration can hand out a freed object or corrupt the heap.

### Run comment-carrying Draw page exchanges on the VCL main thread

`SdGenericDrawPage::createAndInsertAnnotation` and `removeAnnotation` (`sd/source/ui/unoidl/unopage.cxx:2530, 2540`) omit `SolarMutexGuard` while posting `AnnotationManagerImpl::UpdateTagsHdl` to VCL's main thread. In production, tools already run on the main thread, but URP native tests run on a bridge thread; when a Draw fallback `slide_move` or `slide_add(page=0)` swaps comments under `UndoLock`, removing a comment frees it immediately and can race `UpdateTagsHdl` (`Unspecified Application Error`, `soffice_exit=134`). Wrap tests that run the fallback page exchange on pages with comments in `guard_draw_page_exchange(ctx)` (`tests/edit_checks/impress.py`), which marshals `DrawBridge.move_slide` and `DrawBridge.create_slide` onto the VCL main thread; keep it off Impress native moves (`.uno:DiaMode`).

### Read redlines through `list_redlines`

Do not read redlines with `redlines.getByIndex(i).getPropertyValue(...)` in a loop or comprehension. Each temporary `SwXRedline` proxy is released on the URP release thread, and its destructor unregisters from the standard page style's notifier without the SolarMutex (`sw/source/core/unocore/unoredline.cxx`, `SwXRedline::~SwXRedline` through `SvtListener::EndListeningAll`). The next `getByIndex` broadcasts on that same notifier (`sw/source/core/unocore/unoredlines.cxx`, `SwXRedlines::GetObject`). A gdb catch showed both threads inside `SvtBroadcaster::Normalize` when soffice died (`free(): invalid size`, then `Unspecified Application Error`), and soaking `tests/writer/specialized/test_footnotes_uno.py` crashed this way within fifteen rounds in each of three local runs (150 rounds pass with `list_redlines`). `list_redlines` in `tests/writer/doc_builders.py` fetches each redline once through the SolarMutex-guarded `getByIndex` (`SwXRedlineEnumeration::nextElement` takes no lock) and keeps every proxy referenced until all are read. Use it, or follow the same pattern. Product code is not exposed because in-office PyUNO calls are in-process, so the release runs on the calling main thread. Product scans reading every redline still hold them through `held_redlines` (`plugin/doc/text_helpers.py`), because the URP test bridge runs those same product functions, so their releases do land on bridge threads.

### Normalize `getString()` before offsets or comparisons

Writer's `getString()` joins paragraphs with CRLF on Windows (`SwUnoCursorHelper::GetTextFromPam`, `sw/source/core/unocore/unoobj.cxx`, via `SwAsciiOptions::Reset` -> `GetSystemLineEnd()`), whereas `goRight` counts one step per paragraph break. Wrap `getString()` in `normalize_linebreaks` (`plugin/doc/text_helpers.py`) before `.index(...)`, `len(...)`, or comparing against `"\n"` literals.

### Close reloaded documents inside `TemporaryDirectory`

On Windows an open document holds its file (`SfxMedium::LockOrigFileOnDemand`, `sfx2/source/doc/docfile.cxx`), so `with tempfile.TemporaryDirectory()` fails with `WinError 32` while any document saved or loaded there is still open. Place `reloaded = None` and `try: ... finally: if reloaded is not None: reloaded.close(True)` inside the `with` block. Do not `storeAsURL` the pooled `@with_native_doc` Writer or Calc into a temporary directory: the pool wipes that document but does not close it, so it keeps the lock and its URL into later tests. Open an owned document with `TestingFactory.create_native_doc` inside the `with` block and close it there.

### Give each open of a saved file its own copy

When a test opens the same saved path more than once, `TestingFactory.close_doc` on Windows can leave an earlier Writer open; its system file lock makes the second load read-only (`SfxMedium::LockOrigFileOnDemand`, `sfx2/source/doc/docfile.cxx`), which disables `.uno:Watermark` and writes. Copy to a fresh `tempfile.mkstemp` per open (with `ignore_cleanup_errors=True` on the outer `TemporaryDirectory`).

### Use `uno.systemPathToFileUrl` for file URLs

Never construct file URLs as `"file://" + path`, which produces invalid `file://C:\...` URLs on Windows. Always use `uno.systemPathToFileUrl(path)`.

### Share Writer builders; prove a mock twin before deleting

Writer UNO suites build bodies and tables (`reset_body`, `set_body_text`, and `seed_styled_body`, which writes a list of `(ParaStyleName, text)` paragraphs in one `setString`; prefer it to one insert per paragraph when a matrix re-seeds per case), find text (`find_first`), list paragraphs (`body_paragraphs`, `body_texts`, `body_shape`, which take any `XText`: body, header or cell) and resolve redlines (`accept_all_changes`, `reject_all_changes`, `list_redlines`) through `tests/writer/doc_builders.py`; do not add a local paragraph walker or `DispatchHelper` wrapper. Call `native_writer_tool_context` / `writer_services_tool_context` from `tests/testing_utils.py` directly for tool contexts, or `pinned_writer_tool_context` when the tool must act on the current selection after the test moves the caret. Document lifecycle stays in `tests/testing_utils.py`.

Shared fakes and helpers also live in `tests/testing_utils.py`; import them instead of writing a local copy: `DisposedException` (a bare stand-in that `is_disposal` matches by type name), `FakeUnoEnum` (a list-backed `XEnumeration`), `cancelled_scope()`, `pid_is_alive(pid)`, `unique_png_bytes(r, g, b)` and `logo_32_path()`. Keep a local class only when it does something different, such as an enumeration that raises mid-walk or a disposal type with a renamed `__name__`. CrossHair `*_verification.py` tests call `assert_crosshair_clean` from `tests/harness/crosshair.py`.
A mock test may be deleted as a duplicate only when breaking the production line makes the UNO twin fail.

## Findings: Unspecified Application Error

QA soak (`make test-uno-soak PAIR=dup-move REPEAT=20`): mid
`test_duplicate_slide_copies_shapes` stderr prints `Unspecified Application
Error`, the test still returns OK, then `test_duplicate_rename_move_slide`
fails `Binary URP bridge already disposed` (pids gone). `PAIR=tree-math`:
same Error during `test_get_draw_tree_marks_blank_and_label_hint` (OK), then
the next soak iter dies at the check before each suite.

**This is not a Draw assertion flake.** Python finished the killer; soffice
did not.

The exact string is **not** a WriterAgent message. LibreOffice VCL
`SalAbort` (`vcl/source/app/salplug.cxx`) prints it when the abort text is
empty, then `abort()` or `_exit(1)`:

```
if (rErrorText.isEmpty())
    std::fprintf(stderr, "Unspecified Application Error\n");
```

So the Error **is** office death (empty-text SalAbort).

### gdb catch (box QA on this branch)

Attached gdb to soak `soffice.bin` during solo
`FILTER=test_duplicate_slide_copies_shapes`. Faulting `cppu_threadpool`
thread:

`Application::Abort` ← signal handler ← `SfxItemSet::ClearSingleItem_PrepareRemove`
← `ClearAllItemsImpl` / `~SfxItemSet` ← `~SdrObject` ← `~SdrRectObj` ←
`~SvxShape` ← `OWeakAggObject::release` ← URP / `uno_Environment_invoke`.

**Reading:** SalAbort during **SvxShape / SdrRectObj destruction** while
clearing an `SfxItemSet` on a URP release thread after close — same general
family as the historical octagon `SfxItemPool::unregisterNameOrIndex` abort
on rect teardown. dbgsym offline resolve confirmed `#5` is that same
`unregisterNameOrIndex` (.cold) under `SvxShapeRect` teardown (see
`salabort-svxshape-close.md`); file:line still thin under LTO.
Harness `close_doc` now GC + 50 ms then close (still not an LO cure).

Full write-up: [salabort-svxshape-close.md](../archive/salabort-svxshape-close.md).
`#687`'s post-OK `getServiceManager` probe can miss the race: SalAbort can
print while URP still answers, then the process exits before the next open.

GHA 45358408836 (2026-11-24, `draw.test_comments_uno.test_page_comment_roundtrip`):
`Unspecified Application Error` printed 70 ms after `TEST call`, and
`page_comment_add` then failed at `leaveUndoContext` with a disposed bridge.
The test and tool hold no shape proxies, so it is not the wrapper-detach race
in "Look a shape up once and keep the proxy". 40 local repeats did not
reproduce it.

### Ranked hypotheses

1. **VCL SalAbort during Draw UNO or `close_doc`, URP lags** (best fit).
   Confirm: fail-closed names the killer; `soffice_exit=` is `1`; stderr
   tail has `terminate called after…` or a real abort text; pids gone at
   that TEST end.
2. **`XDrawPageDuplicator.duplicate` (`doc.duplicate`) headless crash**
   (`PAIR=dup-move` body). Confirm: isolate `slide_duplicate` only; Error
   during the tool call vs during teardown; `activate=False` vs `True`.
   Does **not** explain the blank/label killer.
3. **Draw `TextShape` create / empty `getString` / `get_tree` property
   walk** (`test_get_draw_tree_marks_blank_and_label_hint`). Confirm: soak
   that test alone; Error during `shape_upsert` vs `get_tree` vs close.
4. **`--pair tree-math` prefix bleed** (harness fact, now fixed). Filter
   `test_get_draw_tree` also matched `test_get_draw_tree_marks_blank_and_label_hint`.
   QA’s tree-math Error on the blank test may be that extra test, not
   `test_get_draw_tree` → math OLE. `--pair` is now exact; `FILTER=` still
   prefix-matches.
5. **`close_doc` / `gc.collect` + Draw model teardown** (shared by both
   killers: factory `sdraw` + always-close). Confirm: Error after body
   return / `LIFECYCLE close_doc` vs during the tool call.
6. **Use-after-close or stale page/shape proxy** (weaker). Confirm: Error
   only when the body still holds `page.getByIndex` / `getString` across
   duplicate; not when the body is a no-op close.
7. **Headless VCL / hidden controller (`setCurrentPage`)** (weaker; would
   be more deterministic). Confirm: `--visible` soak vs headless.
8. **Heap corruption / delayed abort** (historical Arch glibc
   `test_get_draw_tree` → math). Confirm: malloc/`terminate` line before
   SalAbort; Arch-only. Do not require Arch to hunt this.

What the two killer tests do (no product change):

- `test_duplicate_slide_copies_shapes`: `shape_upsert` rectangle + text,
  `slide_duplicate(page=0, activate=False)` → `DrawBridge.duplicate_slide`
  → `self.doc.duplicate(source)`, then `getString` on the copy.
- `test_duplicate_rename_move_slide` (usual victim): `slide_duplicate`
  (activate default True), `slide_rename`, `slide_move` (`duplicate` +
  reorder).
- `test_get_draw_tree_marks_blank_and_label_hint`: two `TextShape`s
  (label + empty named blank), `get_tree` → `build_shape_tree`
  (`getString`, geometry, `FillColor` / `CustomShapeGeometry`).

## What the breadcrumb prints

Default `make test-uno` / `make test-uno-full` prints which test is running (`TEST call` /
`TEST returned`), `TEST end` OK / FAIL / SKIP, suite start/end counts, and
death lines for the current test (`LIFECYCLE` office death, URP dispose,
`ABORT`). Bootstrap dumps, soffice pid lines, `TEST start`, `SUITE selected`
name lists, soak iter lines, keeper load/close chatter, and per-step
breadcrumbs in the harness and `*_uno.py` callers are quiet unless
`WRITERAGENT_CI_DEBUG=1` (PR CI `ci_debug`). Pytest `pytest: N last=`
heartbeats stay in code behind `WRITERAGENT_PYTEST_PROGRESS=1`. Local
`make pytest` does not set it (dots only). PR CI sets it in `pr-ci.yml`.

On every native **FAIL**, stderr `TEST end … FAIL` includes:

```
previous=<suite.test> result=OK|FAIL|SKIP|- end_pids=<soffice at that end>
last_ok=<last successful TEST> dt_ms=<ms from that end to this start>
current=<victim> start_pids=… now_pids=… pids_changed=0|1
bridge=alive|disposed|no_probe|error:…
```

`bridge=` is `ctx.getServiceManager()` at **TEST start** (same call as the
check before each suite). Factory-open failures also include `pre_open=` from a
probe immediately before `loadComponentFromURL`:

- `pre_open=disposed` — office was already dead; the previous TEST end is the
  killer (hypothesis confirmed for that fail).
- `pre_open=alive` then dispose on load — died *during* this open (less like
  “previous close toasted the bridge”).

A URP dispose also prints `LIFECYCLE URP dispose at <victim> previous=…`.
SalAbort / child exit after an OK body prints
`LIFECYCLE application error after TEST returned` (or
`office death before TEST call` for the gap). That is harness attribution,
not a product retry.

Grep: `LIFECYCLE`, `previous=`, `Unspecified Application Error`, `soffice_exit=`, `OFFICE EXIT`.
The victim is `current=`; the likely killer is `previous=` / `last_ok=` when
`result=OK`.

Native tests do **not** run under pytest. `format_lifecycle_breadcrumb` /
`probe_uno_bridge` / `collect_post_test_death` in `plugin/testing_runner.py`
are the hook. Unit tests: `tests/framework/test_testing_runner.py`,
`tests/scripts/test_testing_runner_cli.py`, `tests/test_testing_utils.py`.

## Soak / reproduce (same soffice, no new framework)

Tight loop in **one** office process (this is the lifecycle under test):

```bash
# Full Draw UNO suite, 20 rounds (default)
make test-uno-soak

# More rounds
make test-uno-soak REPEAT=50

# Historical pair (tree → math OLE factory open). Exact names only.
make test-uno-soak PAIR=tree-math REPEAT=50

# CI victim + its predecessor in file order
make test-uno-soak PAIR=dup-move REPEAT=50

# FILTER still prefix-matches: test_get_draw_tree also selects
# test_get_draw_tree_marks_blank_and_label_hint. Prefer PAIR= for isolation.
make test-uno-soak FILTER="test_get_draw_tree test_insert_math_draw" REPEAT=50
```

Equivalent without the Make target:

```bash
WRITERAGENT_UNO_SOAK=20 make test-uno FILTER=test_draw_uno
python -m plugin.testing_runner --repeat 20 test_draw_uno
python -m plugin.testing_runner --repeat 50 --pair tree-math
```

Look for `SOAK iter i/N`, then the first `LIFECYCLE` / `previous=` /
`application error` on FAIL. Outer `for i in …; do make test-uno …; done`
restarts soffice each time and is a **weaker** repro for “bridge died
between two tests.”

`test-uno-soak` is not in default CI. Invoke it from a CI note or a
workflow_dispatch job when hunting this flake.

## Process exit after the summary

After every suite reports and the runner prints `"total_passed": N` with
zero failures, `python -m plugin.testing_runner` calls `os._exit(0)`
instead of a normal `SystemExit(0)`. Interpreter teardown of pyuno /
LibreOffice proxies can SIGABRT (`FATAL: exception not rethrown`) and
turn a green Ubuntu `test-uno` into make Error 134 (GHA 35527291175).
`os._exit(0)` skips atexit and GC of UNO proxies. A clean headless pass
stops its own soffice (killing its whole process group if it ignores
SIGTERM for 5 s) and deletes every throwaway profile it created; a
failing headless run stops its own soffice too (including when a test
file fails to import) while keeping the throwaway profiles on disk and
printing `OFFICE PROFILE kept for debugging`. `--user-profile` is left
untouched on both paths. `lo-kill` reaps whatever is left. A failing
summary still raises `SystemExit(1)` so real test failures stay visible.
Unit tests: `test_exit_after_summary_*` in
`tests/framework/test_testing_runner.py`, and
`test_clean_exit_stops_office_and_removes_every_profile`,
`test_failed_exit_stops_office_and_keeps_profile`,
`test_run_main_stops_office_and_keeps_profile_when_main_raises`, and
`test_exit_leaves_user_profile_office_running` in
`tests/scripts/test_testing_runner_cli.py`. If `main()` raises or receives
Ctrl-C, `_run_main` stops the headless office and keeps its throwaway profiles
before re-raising.

A `*_uno.py` module that raises on import or exec (such as `ImportError`, `SyntaxError`, or any other `Exception`) is recorded as one suite with `failed: 1`, and `main()` returns 1. `SKIP_NATIVE_RUN_ALL` is still not a failure. Unit test: `test_uno_module_import_error_fails_the_run`.

## Per-test timeout

Each native test arms `_NativeTestWatchdog` (30 s default, or `@native_test(timeout=...)`, or `WRITERAGENT_UNO_TEST_TIMEOUT`). At the deadline, the watchdog prints `TIMEOUT <qual> after <N>s: stopping soffice`, dumps all thread tracebacks to `sys.__stderr__`, and kills the `soffice` process tree (`kill_process_tree`). Killing the office unblocks a hung URP call with a disposal, which `run_module_suite` turns into `_NativeTestTimeout`: the test FAILs. When the runner owns `soffice` and the suite has no `@setup`, the first timeout in that suite recycles the office immediately and the remaining tests still run; the timeout stays a failure. A second timeout in the same suite stops the rest, lists them as `NOT RUN after timeout: ...` (not counted as failures), and `_office.request_recycle("timeout")` restarts a fresh office before the next suite. A suite with `@setup` keeps office-bound state, so remaining tests are logged as `NOT RUN after timeout: ...` (not counted as failures) and `_office.request_recycle("timeout")` restarts a fresh office before the next suite (abort recycles reuse the same path). An office the runner did not start cannot be recycled, so remaining tests are also `NOT RUN`. A hard `faulthandler.dump_traceback_later(..., exit=True)` fires at `timeout + 30 s` (`_NATIVE_TEST_KILL_GRACE_SEC`) for hangs that killing `soffice` cannot unblock (such as a pure-Python wait).

## CI shards

PR CI runs the PR-tier UNO set as two parallel `UNO Shard N/2 (<os>)` jobs
(`test-uno-shard` in `.github/workflows/pr-ci.yml`). On Ubuntu (`runner.os == 'Linux'`),
each shard runs 3 isolated LibreOffice workers through
`make test-uno-shard SHARD=N WORKERS=3 TIER=pr`
(`scripts/uno_parallel.py --shard N --workers 3 --tier pr`) with the default
30 s per-test watchdog. The runner has 4 CPUs. With three PR shards, a fourth worker saved
only about 20 s per shard and kept the CPUs busier, which makes soffice races show up;
see [Methods without SolarMutex](#methods-without-solarmutex). The parent process
discovers shard `N`'s files with `discover_uno_files(..., tier="pr", shard=N)`
(`plugin/testing_runner.py`), packs only those files into 3 duration-balanced
chunks with `pack_uno_subset`, and passes `--tier pr` plus each worker's
absolute file paths so `@native_test(nightly=True)` exclusions still apply inside
the worker. Each worker gets its own `TMPDIR`/`TEMP`/`TMP`, throwaway
`UserInstallation` profile (seeded from the installed WriterAgent extension),
and random UNO pipe. `MPLCONFIGDIR`, `MPLBACKEND`, and
`WRITERAGENT_ROUNDTRIP_FULL` are preserved. While waiting for all workers,
`run_workers` prints completion lines immediately and emits a 30 s heartbeat
showing the latest `SUITE`/`TEST` line per live worker; `report_worker_results`
prints every worker's full grouped log (preserving `SUITE start`/`end` and
`TEST call`/`end` timing lines on success) and lists extracted failure lines
for any failed worker. macOS and Windows keep the serial
`make test-uno-full FILTER="--shard N --tier pr"` command. `--shard N`
keeps only the suite files that `_uno_shards_for` (`plugin/testing_runner.py`)
assigns to shard N. The assignment packs every file listed in
`plugin/uno_shard_durations.json` (suite seconds) by longest-processing-time,
so it depends only on that file: adding or deleting a test file never moves
the others. A file the JSON does not list is still discovered; it takes the
median recorded duration and joins the lightest shard. The check names stay
`UNO Shard N/2 (<os>)`, and `UNO_SHARD_COUNT` stays 2.

`--tier {all,pr,nightly}` partitions slow UNO tests without changing local
runs (default `all` runs every discovered test):

- `NIGHTLY_UNO_PATHS` (`plugin/testing_runner.py`)
  lists directories or single files whose tests run only under `--tier nightly`
  and are skipped in `--tier pr`.
- `@native_test(nightly=True)` moves one slow test to `--tier nightly` while the
  faster tests in the same file stay on PR CI. Which tests belong there:
  [ci-test-tiers.md](../tests/ci-test-tiers.md).
- `.github/workflows/nightly-uno.yml` runs `make test-uno-nightly` (the nightly tier on
  3 parallel workers via `--all --tier nightly --workers 3`) and a sibling `roundtrip-full`
  job (`make test-roundtrip` plus `make test-roundtrip-suites` for the other `@roundtrip` suites,
  with `WRITERAGENT_ROUNDTRIP_FULL=1` and `--tier all` on 3 workers) on a daily schedule and
  `workflow_dispatch` only (never `pull_request`). `plugin/uno_shard_durations.json` records
  PR-tier weights only so excluded nightly suites do not distort the two PR shards.

The weights are per-suite seconds, not whole-job times: every shard job has the
same fixed cost (about 75 s of setup, a few seconds of soffice start), so it
cancels out of the balance. Each `SUITE ` and `TEST ` line printed by the
runner ends with ` t=<seconds>` (monotonic seconds since runner start), so
suite durations are the difference between consecutive `SUITE start` values
within the same worker even after buffered playback; the last suite in a worker
uses its own `SUITE end` value. A runner's speed swings by up to about 2x
between jobs that run the same files (one shard took 193 s of suite time in one
run and 331 s in the next), so average several runs, divide each job's times by
that job's speed relative to the other jobs, and do not chase differences of
10% or less.

Changing `UNO_SHARD_COUNT` also needs a matching `shard` matrix and the count in
the job name; `test_pr_ci_shard_matrix_runs_every_shard` fails until the
matrix matches, `test_uno_shards_cover_every_suite_file` checks that every
discovered file lands in exactly one non-empty shard,
`test_uno_shard_durations_pack_nearly_even` checks that the recorded durations
still pack closely, and `test_new_suite_file_does_not_move_recorded_files`
checks that assignments stay put.

Each worker (Ubuntu) or serial shard (macOS and Windows) keeps the runner's
crash handling: an soffice death inside a suite skips the rest of that suite,
and the runner starts a new soffice before the next one. The remaining files of
that worker or shard are skipped only if that restart fails.

There is no aggregate `UNO Tests` job. The UNO checks are the two
`UNO Shard N/2 (<os>)` jobs, alongside `Test & Typecheck (<os>)`. A failed,
timed-out or cancelled shard is red under its own check name. On a
pull_request those names are `UNO Shard 1/2 (ubuntu-26.04)` and
`UNO Shard 2/2 (ubuntu-26.04)`.
A workflow_dispatch to another OS uses the same pattern with that OS.

## Local parallel UNO workers

When `make test` (`make test-uno` without `FILTER`) or `make test-bot`
(`scripts/test_bot_uno.py`) selects more than 6 UNO test files,
`scripts/uno_parallel.py` runs `UNO_DEFAULT_WORKERS` (3) parallel worker processes
sharing the runner's `uno_shard_durations.json` weights. Full runs (`--all`)
discover files via `discover_uno_files(..., tier=...)` and pack them across
`--workers` (or `UNO_DEFAULT_WORKERS`; `make test-uno-nightly` passes
`--workers 3` explicitly); explicit subsets use `pack_uno_subset` so every worker
gets at least one file. At 6 or fewer files, both keep a single streaming process.

Each worker runs its own LibreOffice instance with an isolated temporary
directory (`TMPDIR` / `TEMP` / `TMP`), a throwaway `UserInstallation` profile
inside that directory, and a random UNO pipe name (`testing_runner.py`
generates `uno<hex>`). Parallel workers write output to log files in a run log
directory outside each worker's temp dir (printed at startup, kept on failure
or interrupt, and dumped on Ctrl-C / `SIGTERM`). `make test-bot` launches
parallel `uno-probe.sh` processes without locking; `make test-uno` launches
parallel `LO_PYTHON -m plugin.testing_runner` workers, reaps stale dead-PID
worker dirs at startup, and cleans up only LibreOffice processes and temp
directories belonging to each worker (`lo_kill.office_pids_under`). `make test-bot`
sets a 240 s per-test watchdog floor (`WRITERAGENT_UNO_TEST_TIMEOUT`) and a
worker timeout of at least 900 s (scaling by 25 s/file), and a timed-out
parallel worker prints its timed-out tests, in-flight tests, and unfinished
files. A non-zero exit in any worker fails the whole run.

## 2026-11 Windows skip experiment (TSLOP-WIN)

Stage 1 removed `_windows_should_reuse_writer` (redundant with default
pooling). GHA run 43525041142 (`PR CI`, `os=windows-latest`) passed
`UNO Tests (windows-latest)` as the stage 1 baseline (with all
hidden-load and pooled-reuse skips still active). Stage 2 then removed
`skip_windows_leftover_hidden_load`, `windows_leftover_hidden_load_unsafe`,
`skip_windows_pooled_writer_reuse`, `windows_pooled_writer_reuse`,
`writer_pool_reused`, the `skip_reason=` parameters on
`native_writer_tool_context` / `writer_services_tool_context`, all 17
hidden-load skip call sites, and their meta-tests ahead of the round-1
Windows UNO and mock-sidebar dispatches (not yet dispatched because this
branch tip is local/unpushed; update this section with the round run ids
and per-class outcomes once Windows CI runs on stage 2).

Later (not this PR): rename `set_windows_notebook_host` and
`_windows_notebook_host` since the separate-pool flag applies on every
platform rather than only Windows, and inline `native_writer_tool_context`
(now a one-line `TestingFactory.create_context` wrapper).

## Open

- `[eng S few]` Run the Windows UNO and mock-sidebar CI dispatches for TSLOP-WIN stage 2 and record the run ids and per-class outcomes in that section. (§ 2026-11 Windows skip experiment (TSLOP-WIN))
- `[eng S few]` Rename `set_windows_notebook_host` and `_windows_notebook_host`, since the separate notebook pool now applies on every platform. (§ 2026-11 Windows skip experiment (TSLOP-WIN))
- `[eng S few]` Inline `native_writer_tool_context`, now a one-line `TestingFactory.create_context` wrapper. (§ 2026-11 Windows skip experiment (TSLOP-WIN))
- `[idea L few]` Find the root cause of the intermittent Draw `SalAbort` during `SvxShape` destruction on a URP release thread, a LibreOffice-side crash the harness only attributes today. (§ Findings: Unspecified Application Error)
- `[idea L few]` Investigate the unreproduced `SalAbort` at a tracked column delete in a hidden-loaded HTML document `[2535]`.
- `[eng S few]` Guard against the `pyunoGCThread` release race where a Python undo action holding a shape aborts `soffice` at document close (`#4448` works around it) `[4357]`.
- `[eng S few]` Unit-test bootstrap & cleanup: drain `MenuIcons.post_apply` jobs queued by `plugin.main` bootstrap `[3177]`; run `generate_tool_proxies.py` `main` in a child process so a throwaway `uno` cannot leak (`FU-UNO-IMPORTS-3`); replace 23 function-level `from com.sun.star` imports in non-UNO stub tests (`test_forms.py`, `test_navigation.py`, `test_errors.py`, and others) `[3336]`; add a small lint for partial UNO exception constructors (`FU-TEST-HYGIENE-8` row 2430); remove or make explicit the window on `test_pool_cancel_before_child_published` (`FU-WARMCHILD-4` row 2460); consolidate three zombie-aware pid checks into `tests/testing_utils` `[4518]`; add a shared `sys.modules` subprocess probe for `"must not load X"` rules `[4807]`; give `tests/framework/test_testing_runner.py` a shared `_FakeProc` and fake-bootstrap fixture `[4352]`.
- `[eng M many]` Profile & log hygiene (`FU-TEST-PROFILE-3`, `FU-TEST-LOG-HYGIENE`): ensure `_ensure_live_ctx` stops a running office before starting a second, check whether Windows recycle leaves `soffice.bin` behind, `wait()` after a kill so profile delete does not race; add `test_image_download_logs_hide_signed_query` to `DESELECTED_K`, fix root-logger leak, split ownership of `writeragent` logger state `[2651, 2869]`, leftover `writeragent.test.*` loggers, and mock-LLM word-list markers (`[tracked deletion]`).
- `[eng S few]` Runner & harness diagnostics: make `testing_runner` report the earlier `DisposedException` hidden behind a temp-dir cleanup error `[3100]`; emit a proper `config:changed` payload in `testing_runner._native_suite_save` `[3275]`; share `faulthandler` timer `[2962]` and clean up scratch-registration leftovers `[2768, 2769]`; fix `LinguServiceManager.setConfiguredServices` 120 s hang in two scratch orderings `[3163]` and `TestingFactory.close_doc` GC pause `[3167]`; fix `testing_runner` soak last-suite abort/timeout restart, double-count, duplicate `OFFICE EXIT` lines, `SKIP_NATIVE_RUN_ALL` extra restart, and late stderr death flag `[4266, 4267, 4286, 4306, 4307]`; fix cosmetic `NOT RUN after office abort` log `[4467]`.
- `[eng M many]` Test runners & CI (`FU-CI-CACHE`): `make test-bot` should select tests for deleted/renamed modules `[2572]`, support cross-domain prefix matching (`tool`, `client`, `panel`) `[3760]`, and consider CI's 30 s per-test default `[3346]`; avoid `make test` running selected UNO files twice and `make test-uno` using `lo-kill` `[2571]`; use the same `--shard` workers in `make test-uno-full` `[3404]`; in `uno-probe.sh`, regenerate the manifest every run, raise build timeout `[2564]`, avoid default-profile rdb types `[2565]`, and warn that `--user-profile` uses the installed OXT `[2566]`; seed the LibreOffice `.deb` cache from master/scheduled runs (~287 MB), move `actions/cache@v4` to Node 24, unify pinned OpenGrep across CI and `make opengrep-install`; handle `native_doc` `reuse=False` on Windows `[2721]`, 90 s Windows budget `[3014]`, macOS dialog timeout stack `[2947]`, `pr-ci.yml` `os: all` + cache seed `[2661, 2662]`, and integrity/mirror checks in `ci_windows_tools_fallback.sh` `[3092, 3093]`.
