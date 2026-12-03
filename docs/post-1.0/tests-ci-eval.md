# Post-1.0: Tests, CI, eval, and docs

Deferred test, CI, eval, and documentation items from the Nov 24 (`1124f`) and Nov 28–30 triage rounds.

## Unit tests and UNO test harness

- Run `generate_tool_proxies.py` `main` in a child process in the tests so a throwaway `uno` cannot leak (`FU-UNO-IMPORTS-3`).
- `test_pool_cancel_before_child_published` overlaps the newer deterministic test and can land the cancel too early (`FU-WARMCHILD-4` row 2460).
- Other stop-race tests in `test_tts_service.py` may share the unjoined-producer race [3032].
- `_reset_calc_doc` restores no document calc options [3055].
- Unit tests that reach `plugin.main` bootstrap queue `MenuIcons.post_apply` jobs nothing drains [3177]. Run `reset_geometric_runtime_for_tests` alongside the bus restore [3192].
- After the orphan-soffice flake fix, check whether Windows recycle leaves `soffice.bin` behind, drop the redundant second `_GEO_FLAG_KEY` write, and `wait()` after a kill so profile delete does not race the process (`FU-TEST-PROFILE-3`).
- Leftover log-hygiene nits: root-logger leak, split ownership of `writeragent` logger state [2651, 2869], leftover `writeragent.test.*` loggers, and mock-LLM word-list markers (`[tracked deletion]`) (`FU-TEST-LOG-HYGIENE`).
- Bind same-shape refetch lists in `test_image_egress_uno.py` if those calls are still unbound, and add a small lint for partial UNO exception constructors (`FU-TEST-HYGIENE-8`).
- Tests could take the created shape from the tool result instead of refetching it; that needs a product change [3345].
- Shared builders, remaining parts: two `_para_with` copies, `hyperlink_fixup` and `html_export` suites, a `text=` host for `insert_named_table`, moving `strike_*` into `doc_builders.py`, two Draw `_exec_tool` wrappers [2611, 2612, 2613, 2616, 2617]. Mock-twin deletions need mutation proof [2618]. A second fake portion in `test_edit_review.py` [2704].
- 23 function-level `from com.sun.star` imports remain in non-UNO stub tests (`test_forms.py`, `test_navigation.py`, `test_errors.py`, and others) [3336].
- A check for call-time imports in shipped modules [2675]. A real grammar-thread walk test [2679].
- The shared `faulthandler` timer [2962]; scratch-registration leftovers [2768, 2769].
- `testing_runner._native_suite_save` emits a hand-built `config:changed` payload [3275].
- Make the runner report the earlier `DisposedException` hidden behind a temp-dir cleanup error [3100].
- `LinguServiceManager.setConfiguredServices` hung for 120 s in two scratch orderings the real test does not use [3163]. The same GC pause in `TestingFactory.close_doc` [3167].
- `research_uno.py:82` still `storeAsURL`s the pooled Calc into a deleted temporary directory; leave it until Windows CI history allows a fix [3296].
- `except (ProcessLookupError, PermissionError, OSError)` in `scripts/crosshair_stream.py` [3088].

## Test runners, CI, and packaging

- `make test-bot`: deleted and renamed modules select no tests [2572]; `make test` runs selected UNO files twice and `make test-uno` uses `lo-kill` [2571]. Should `make test-bot` use CI's 30 s per-test default so timeouts surface locally first [3346]?
- `uno-probe.sh`: regenerate the manifest every run and raise the build timeout [2564]; rdb types may come from the default profile [2565]; warn that `--user-profile` uses the installed OXT [2566].
- Build the release bundle outside the system temp dir so `/tmp`-sensitive production predicates are tested the way users hit them [3273].
- Seed the LibreOffice `.deb` cache from a master or scheduled run so PRs stop storing about 287 MB each; move `actions/cache@v4` to a Node 24 release; use the same pinned OpenGrep version on macOS/Windows CI and `make opengrep-install` (`FU-CI-CACHE` rows 2396, 2397, 2398, 2403).
- Windows and macOS: `native_doc` turns `reuse=False` into reuse on Windows [2721]; watch the first Windows runs for the 90 s budget [3014]; a native stack if the macOS dialog test still times out [2947]; one `pr-ci.yml` dispatch with `os: all` and a look at the cache seed [2661, 2662].
- `ci_windows_tools_fallback.sh` downloads the LibreOffice MSI with no integrity check [3092]. Retry through the `.meta4` mirror list if signature mismatches show up [3093].

## Eval and corpus

- Skip `FU-EVAL-CLEAN-6` as a bundle: the string-harness `apply_style` still restyles only Default paragraphs on `full_document`, accepts unknown style names, and wraps bare list or table markup; `apply_content` stringifies non-string list items instead of returning `INVALID_PARAM`; a bare line with an entity and no tags is not decoded (rows 2456–2459, 2485, 2486). Fidelity belongs in the real-LibreOffice lane; `eval_worlds.py` is now frozen.
- `parse_table_source_spec` still `str()`s a bool, list, or dict in `tables[].file` / `sheet` / `named_range` / `range` and names the Python repr (`FU-CLEANUP-8`).
- More corpus documents: first-page and left headers, landscape sections, text boxes.

## Docs

- Add the missing `load_frame_styles` and `load_numbering_styles` parameters to `docs/writer/llm-styles.md` (`FU-UNO-IMPORTS-3`).
- Stale compute/Online status on master after #3985: `numpy-jailsafe.md` still says F3/F6/F7 are "not yet on Gerrit" / "not coded", AddIn `timeout_ms` is still called "deferred", `calc_range.py` and `formula_worker.py` comments state unmerged Gerrit behaviour as fact, and the README labels `stateful_session` with `mode="shared"`, which the service ignores (`FU-COMPUTE-DOCS-1124F` rows 2495–2497, 2513–2516).
- When Gerrit 19188 merges, delete `json_peel.py` and the peel branch; when 21286 merges, drop "in review" from `py-data-shapes.md` (`FU-COMPUTE-DOCS-1124F`).
- Pin the multi-argument flat Online cases if they still have no test (`FU-COMPUTE-DOCS-1124F`).
