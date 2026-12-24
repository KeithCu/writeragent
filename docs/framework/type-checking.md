# Static type checking (`ty`)

WriterAgent uses [Astral’s `ty`](https://docs.astral.sh/ty/) on the `plugin/` tree. This document covers **what changed in the code** (especially UNO and extension patterns), **where** it landed, and the **minimum tooling** needed to run the checker. Quick-reference annotation rules are in [Other recurring fixes](#other-recurring-fixes-non-uno) below.

---

## Outcome

| Stage | Notes |
|--------|--------|
| Initial | On the order of **1000+** diagnostics before scoping (including vendored `plugin/contrib` and noisy test-only code). |
| After narrowing | Excluding **`plugin/contrib`**, **`plugin/lib`** (vendored wheels / pip `--target` trees), and **`plugin/tests`** via `pyproject.toml` focused work on application code; one documented pass fixed on the order of **~141** categorized issues in that scope. |
| Final | **`ty check`** reports **no errors** for the configured include set. **`make typecheck`** runs **`ruff-for-build`** and **`bare-underscore-check`**, then full **`ty`** plus incremental **`basedpyright`** (scoped to staged, unstaged, and untracked Python files via [`scripts/typecheck_incremental.py`](../../scripts/typecheck_incremental.py) — run `make typecheck` before each commit; falls back to the full Basedpyright target if its config file changed) in one parallel batch. **`mypy`**, **bandit**, **opengrep**, **`pyspector`**, and **`thread-safety-lint`** are not part of default local `make typecheck` (run those targets by hand if needed). Note that incremental **`basedpyright`** will not report errors in unchanged files broken by a signature change; CI's full run catches those. **`scripts/run_timed.py`** buffers each tool’s stdout/stderr and prints one labeled block when that tool finishes so progress bars do not interleave. **`make typecheck-full`** (also triggered by **`CI=true`** or **`TYPECHECK_FULL=1`**, and used by PR CI and **`make release`**) runs every checker on its full scope, including **`thread-safety-lint`** and Basedpyright with **`pyrightconfig.full.json`** (**`useLibraryCodeForTypes = true`**). **`make test`** runs **`typecheck`** (full in CI), then pytest and LO tests. |

Static checking does **not** prove LibreOffice runtime behavior: UNO remains highly dynamic. The goal is consistent annotations, usable stubs, and fewer accidental mistakes in Python code.

---

## Tooling (short)

- **`pyproject.toml`** — `[tool.ty.src]`: `include = ["plugin", "compute_service"]`, `exclude` lists the vendored folders under `plugin/contrib` one by one, plus `plugin/lib` and `plugin/tests`. Ruff and Basedpyright use the same list, so all three check `plugin/contrib/compiled_python_executor` (except `_gates.py`, which derives from smolagents). Add a new vendored folder to the three lists and to `pyrightconfig.full.json`. Mypy and Pyrefly still exclude all of `plugin/contrib`. The `plugin/*/venv/` source packages are checked too: ty skips directories named `venv` by default, and `"!**/venv/"` turns that off; optional packages missing from the dev group go in `[tool.ty.analysis]` `allowed-unresolved-imports`.
- **`Makefile`** — `make ty`: ensures `import uno` (via `make fix-uno` if needed), then `python -m ty check --exclude plugin/lib/`.
- **Dev dependency**: **`types-unopy`** (LibreOffice API stubs, installed via `uv sync --frozen --dev`). **`make fix-uno`** links system UNO into `.venv` so `uno` and `com.sun.star` resolve; without that, the checker cannot see extension types. A missing `.venv` or missing system `uno.py` produces a non-zero exit and error output on stderr even under `-q`.
- **Windows / ARM64 note**: **`make fix-uno`** is a static-analysis helper, not proof that external Python can run PyUNO. On Windows, especially ARM64, LibreOffice's `pyuno.pyd` still depends on matching Python ABI and native DLL loading; the extension runtime uses LibreOffice's own Python. **`pyspector`** is omitted from the dev group on Windows CPython 3.13 (no wheel; the sdist needs the Windows SDK to link). On Windows, **`make pyspector`** skips when the import is missing, so **`uv sync`** and **`make typecheck`** still finish. Linux and macOS keep the wheel and run the scan. **`scripts/run_pyspector.py`** and **`scripts/run_timed.py`** pin stdio to UTF-8 so PySpector's banner (U+1F4A1) does not crash a cp1252 console; PR CI also sets `PYTHONUTF8=1` and installs Opengrep on Windows (Linux/macOS already did).
- **Pinned opengrep CLI**: PR CI (Ubuntu, macOS, Windows) and `make opengrep-install` share [`scripts/install_opengrep.py`](../../scripts/install_opengrep.py), which pins `OPENGREP_VERSION` and per-platform SHA-256 digests in `OPENGREP_ASSETS`. To upgrade, update the version and digests in [`scripts/install_opengrep.py`](../../scripts/install_opengrep.py) from the GitHub release assets (a major release may rename assets).

### mypy (optional)

- **`make mypy`** — same prelude as `ty` (`make manifest`, `import uno` → `make fix-uno`), then **`python -m mypy`** using **`[tool.mypy]`** in `pyproject.toml`.
- **Not** part of **`make build`** or default local **`make typecheck`**. It **is** part of **`make typecheck-full`** (PR CI, **`CI=true`** / **`TYPECHECK_FULL=1`**, and **`make release`**). Use standalone **`make mypy`** to compare against **`ty`**. Mypy often reports issues `ty` does not (and vice versa).
- **Scope**: `packages = ["plugin", "compute_service"]` with path **`exclude`** plus **`[[tool.mypy.overrides]]`** `ignore_errors = true` for **`plugin.contrib.*`**, **`plugin.lib.*`**, and **`plugin.tests.*`**. Plain `exclude` alone does not stop mypy from checking vendored trees when resolving the `plugin` package, so the overrides mirror ty’s “no contrib / no lib / no tests” intent. **`pint` / `pint.*`** use **`follow_imports = "skip"`** so mypy does not parse third-party internals (`python_version = "3.11"` cannot read pint 0.26 PEP 695 type-params; GHA 34520496629). Do **not** bump that mypy version to 3.12 to “fix” pint.
- **CI install**: PR CI and CrossHair deep use **`uv sync --frozen --dev`**. **`uv.lock` is tracked** (it used to be in `.gitignore`, so unfrozen `uv sync --dev` resolved unpinned extras from PyPI and pulled pint 0.26 the day it shipped — typecheck died before any UNO test; GHA 34520496629 / 34520753637). Dev extra pins **`pint>=0.25.3,<0.26`**.
- **Stubs**: **`types-requests`**, **`types-unopy`**, and overrides for **`officehelper`** are configured for a usable first run; remaining diagnostics are normal application code until you tighten further. Venv-only packages (e.g. **`sounddevice`** for sidebar recording) are type-checked only when imported inside `plugin/scripting/venv/`.

### Basedpyright

- **`make basedpyright`** — same prelude as **`ty`** / **`mypy`** (`make manifest`, then **`import uno`** → **`make fix-uno`** if needed), then **`python -m basedpyright`** using **`[tool.basedpyright]`** in **`pyproject.toml`** (`include` / **`exclude`** mirror **`ty`**). Daily **`make typecheck`** sets **`useLibraryCodeForTypes = false`** so Basedpyright does not parse numpy/pandas implementation.
- **`make typecheck-full`** / **`make release`** use **`pyrightconfig.full.json`** (same include/exclude and report flags, **`useLibraryCodeForTypes = true`**). That file must stay in the repo: **`basedpyright -p`** on a missing path does not reuse **`pyproject.toml`**; it falls back to default include (the whole checkout, including **`.venv`**) and can run for many minutes. **`basedpyright-full-run`** fails fast if the file is absent.
- **Not** part of **`make build`** alone; **`make typecheck`** and **`make test`** use the fast Basedpyright pass; **`make release`** uses **`typecheck-full`**. Diagnostics overlap Pylance in the editor; use standalone **`make basedpyright`** for a quick CLI pass.
- **Mode**: `typeCheckingMode = "all"` with unknown-type rules and project-idiom rules turned off so the gate stays useful. **On:** `reportMissingParameterType`, `reportMissingTypeArgument`, and `reportUnannotatedClassAttribute` (after leftover mop and instance-attr farms #864–#867). Enum members stay exempt; do not silence the class-attr rule with `@final`. Intentionally disabled (see comments in **`pyproject.toml`**):
  - **Idiom conflicts:** `reportConstantRedefinition` (UNO ImportError fallbacks), `reportImplicitAbstractClass` (tool `*Base` without `execute`), `reportPrivateLocalImportUsage` (facade re-exports), `reportUnnecessaryIsInstance` / `Cast` / `Comparison`, `reportUnreachable`, `reportMissingTypeStubs`, `reportCallInDefaultInitializer`, `reportUnsafeMultipleInheritance`, `reportMissingSuperCall` (UNO listeners / mixins skipping `super().__init__()`).
  - **Style / noise:** `reportImplicitStringConcatenation` (long prompts), `reportUnnecessaryTypeIgnoreComment` (ty/mypy ignores), plus the existing unused-parameter / deprecated / import-cycle disables.
  - **`reportMissingModuleSource`** / **`reportMissingImports`** stay off / none for `com.sun.star.*` stub resolution.
- **Status:** **`make basedpyright`** / **`make typecheck`** are green for this configured include set (optional-access and unbound-local batches such as Draw **`get_active_page()`** guards already shipped). Do **not** start another “drive down Basedpyright” pass, and do **not** re-enable the idiom rules above without a coordinated code change. New code must still satisfy the gate; the patterns below are how, not a backlog.

### Pyrefly (experimental)

- **[Pyrefly](https://pyrefly.org/)** — Meta’s Rust-based type checker and language server; **`make pyrefly`** runs **`python -m pyrefly check`** with the same **`import uno`** / **`make fix-uno`** prelude as **`make basedpyright`**.
- **Not** part of **`make typecheck`** or **`make test`**. Use as an optional fourth opinion while triaging; **`[tool.pyrefly]`** in **`pyproject.toml`** sets **`project-includes`**, **`project-excludes`**, and **`python-version`** (see [Pyrefly configuration](https://pyrefly.org/en/docs/configuration/)).
- Like other static checkers, Pyrefly treats **`typing.TYPE_CHECKING` as true**, so imports and types under **`if TYPE_CHECKING:`** participate in analysis. Config sets **`search-path = ["."]`** so **`from plugin...`** in those blocks resolves from the repo root, and **`check-unannotated-defs`**, **`infer-return-types`**, and **`infer-with-first-use`** match Pyrefly’s defaults for full analysis of checked modules.
- Until the project drives Pyrefly to **zero errors**, CI should not gate on it; treat output as experimental signal alongside ty/mypy/basedpyright.

### Vulture (dead code detection)

- **`make vulture`** — runs `vulture` configured via `[tool.vulture]` in `pyproject.toml`.
- Whitelist file: [`vulture_whitelist.py`](../../vulture_whitelist.py) captures registry-registered tools, UNO callbacks/listeners, and test-only code so static dead code analysis does not flag dynamic reflection points.
- Exclusions: `plugin/scripting/writeragent_api.py` (public scripting API).

---

## Basedpyright vs `ty` and mypy (what differed in practice)

All three tools share **`types-unopy`**, **`make fix-uno`**, and the same **`plugin/`** scope (lib, tests and vendored contrib folders excluded). **`make typecheck`** runs **`ruff-for-build`** and **`bare-underscore-check`**, then full **`ty`** plus incremental **`basedpyright`** on changed Python files in parallel. **`make typecheck-full`** (and **`CI=true`** / **`TYPECHECK_FULL=1`**) also runs **`mypy`**, **bandit**, **opengrep**, **`pyspector`**, **`thread-safety-lint`**, and Basedpyright library-source analysis on their full scope. **`make test`** runs **`typecheck`**, then tests. **`make release`** runs **`typecheck-full`**. Basedpyright is stricter than **`ty`** / **`mypy`** on optional access, overrides, and JSON-shaped **`Any`**; those differences are why the local Basedpyright gate exists. The catalog below is **what we already fixed**, so new code can copy the same patterns.

### Optional and `None` narrowing

- **`reportOptionalMemberAccess`**: Pyright is aggressive about **calling methods on values that may be `None`**. **`DrawBridge.get_active_page()`** can return **`None`**; Draw shape tools in **`plugin/draw/shapes.py`** already **`if page is None:`** before **`page.getCount()`** / other use. Copy that guard (or raise) on new call sites — do not treat this as an open cleanup.
- **`reportPossiblyUnboundVariable`**: Assignments only on some branches (e.g. **`compiled`** only inside **`if use_regex:`**) can be flagged when a later branch uses the name. **Fix**: initialize before the branch (**`compiled = None`**) (**`search.py`**).

### Overrides, bases, and variance

- **`reportIncompatibleMethodOverride`**: Pyright checks **return types and container types** against **`types-unopy`** strictly. Examples: **`XDispatchProvider.queryDispatch`** returning **`None`** where the stub expects **`XDispatch`**, or **`queryDispatches`** returning a **list** where the stub expects a **tuple**. Runtime UNO often allows this; **fix** is either to match the stub shape or a **targeted `# pyright: ignore[reportIncompatibleMethodOverride]`** on that method (**`DispatchHandler`** in **`main.py`**).
- **`reportGeneralTypeIssues`**: A **second base class** loaded from the Java/IDL bridge (e.g. **`XPromptFunction`** from **`org.extension.writeragent`**) is not always treated as a valid class base. **Fix**: stub base inheriting **`unohelper.Base`** for **`ImportError`** fallbacks, plus **`# pyright: ignore[reportGeneralTypeIssues]`** on the concrete class when the real IDL base is present (**`prompt_addin.py`** / **`python/addin.py`**).
- **`reportIncompatibleVariableOverride`**: Multiple mixins declaring the **same attribute** (e.g. **`client`**) with types that Pyright considers **incompatible under invariance** (mutable **`Protocol`** fields vs concrete class). **`ty`** may not emit the same diagnostic; resolving it may require aligning annotations, widening a **`Protocol`** field, or structural refactors (**chatbot panel / mixins**).
- **`list` invariance** (Pyright / strict typing): Passing **`list[ChatMessage]`** where an API is typed as **`list[ChatMessage | dict[...]]`** can fail in Pyright; **`ty`** may be looser. **Fix**: **`cast(...)`** or widen the target API type (**`smol_model`** paths).

### Config and JSON-shaped values

- **`reportArgumentType`** on **`int(...)`**: **`get_config(key)`** is effectively **JSON-shaped** (**`Any`** / wide unions). Pyright rejects **`int(get_config(...))`** when the inferred type includes non-numeric shapes. **Fix**: use **`get_config_int` / `get_config_str`** with an explicit **`-> int`** (or **`str`**) helper signature (**`config.py`**, call sites such as **`prompt_function.py`** for `=PROMPT()`).

### `dict` payload widening

- If the first assignments build a **`dict[str, str]`**, later **`payload["details"] = {...}`** can fail in Pyright. **`ty`** may not flag the same. **Fix**: annotate **`payload: dict[str, Any]`** or **`cast(dict[str, Any], ...)`** (**`format_error_payload`**, tool schema merges in **`tool.py`**).

### `getattr` / UNO context chains

- Nested patterns like **`getattr(ctx_any, "ServiceManager", getattr(ctx_any, "getServiceManager", lambda: None)())`** triggered **`reportAttributeAccessIssue`** / optional access on **`Any`**. **Fix**: small helper or sequential **`getattr`** + **`callable`** checks, **`assert smgr is not None`**, then **`cast(Any, smgr).createInstanceWithContext(...)`** (**`uno_context`**, **`dialogs.load_writeragent_dialog_detail`**, [**`images.py`**](../../plugin/writer/images/images.py), **`queue_executor`**, **`main`** icon loading).

### Import / branch typing quirks

- **`urllib`**: Importing **`urllib.error`** (or similar) **inside** a function that also uses **`urllib.request`** / **`urllib.parse`** can make Pyright **narrow** the **`urllib`** package incorrectly. Prefer **module-level** imports for **`urllib`** submodules.
- **`try` / `except ImportError`**: Fallback functions like **`def is_writer(model): return False`** can be inferred as **`-> Literal[False]`** while the imported symbol is **`(Any) -> bool`**, producing **`reportAssignmentType`** when both arms assign into one logical “slot”. **Fix**: explicit **`-> bool`** on the fallbacks.

### Optional modules and guards

- **`sqlite3`** may be typed as optional; Pyright wants **`assert sqlite3 is not None`** on paths that use it after **`HAS_SQLITE`**.
- **`user_config_dir()`** as **`str | None`**: filesystem stores should **`raise ConfigError`** rather than joining on **`None`** (**`MemoryStore`**).

### smolagents and FSM helpers

- **`model_output`** not always **`str`**: guard with **`isinstance`** or **`str(...)`** before **`strip()`** (several agent/chat paths).

### Cross-check workflow

After Basedpyright-driven edits, run **`make ty`** (or **`make typecheck`**) anyway: fixes for Basedpyright do **not** always change **`ty`**, and occasionally one tool will disagree. **`make build`** enforces **`ty`**; default **`make typecheck`** enforces **`ty`** and Basedpyright; **`make typecheck-full`** / **`make release`** / PR CI also enforce mypy.

---

## UNO and extension-heavy patterns (what actually changed)

These are the recurring themes that dominated the cleanup, beyond “add `str | None` everywhere.”

### 1. `com.sun.star` imports and optional UNO

Many modules import constants from `com.sun.star.*`. Stubs or resolution can fail; some code paths must run **without** LibreOffice (tests, analysis). The pattern is: **try real imports**, else **`cast(Any, …)`** integer stand-ins so the rest of the module still type-checks.

See [`plugin/calc/error_detector.py`](../../plugin/calc/error_detector.py) (and similarly analyzer/inspector): `CellContentType`, `FormulaResult`, and a fallback branch with `cast(Any, 0)` … `cast(Any, 4)`.

Some imports stay as `# type: ignore[unresolved-import]` where the checker still cannot resolve a particular `com.sun.star` module path.

### 2. Structs, `Any`, and callbacks

`uno.createUnoStruct("com.sun.star.beans.PropertyValue")` and similar return values that stubs treat loosely. The codebase uses **`cast(Any, …)`** where a struct is built and passed through (e.g. `create_property_value` in [`plugin/framework/uno_context.py`](../../plugin/framework/uno_context.py)).

The `uno` stubs do not declare `uno.Any`. Call **`uno_any(type_name, value)`** from [`plugin/framework/uno_context.py`](../../plugin/framework/uno_context.py), which holds the one `cast("Any", uno)`, and pass the result through plain `uno.invoke(...)`. The Opengrep rule `uno-any-cast-outside-owner` (`tests/semgrep/uno_thread_safety.yml`) fails `make typecheck` on a `cast("Any", uno)` anywhere else.

`make typecheck` also runs `scripts/fix_bare_underscore_throwaways.py --check` (target `bare-underscore-check`), which fails on any bare `_` binding under `plugin/` or `compute_service/`; run the script without `--check` to rename them to `_unused`.

### 3. Listener / interface overrides: **parameter names matter**

`types-unopy` expects **the same parameter names as the `.pyi` stubs**. Implementations of `XActionListener`, `XEventListener`, etc. must use names like **`rEvent`** and **`Source`**, not arbitrary `ev` / `e`, or `ty` raises **`invalid-method-override`**.

Examples: [`plugin/chatbot/dialogs.py`](../../plugin/chatbot/dialogs.py) (`TabListener`: `actionPerformed(self, rEvent)`, `disposing(self, Source)`), [`plugin/chatbot/panel_resize.py`](../../plugin/chatbot/panel_resize.py) (`on_window_resized(self, rEvent)` and use of `rEvent.Source`).

### 4. `queryInterface` and dynamic objects

Runtime UNO uses **`queryInterface`** heavily; return types are often opaque. Class-based `queryInterface` can be unreliable under pyuno (see `AGENTS.md`); typing-wise, code may need **`# type: ignore[attr-defined]`** or narrow casts after a successful query. Draw/Writer code that obtains `XSelectionSupplier` and similar follows this pattern.

### 5. Host protocols: **`Protocol` for the host**

`ToolCallingMixin` and `SendHandlersMixin` are composed onto `SendButtonListener`. Panel fields in [`plugin/chatbot/tool_loop.py`](../../plugin/chatbot/tool_loop.py) are read on `self._panel: Any`.

### 6. `TYPE_CHECKING` imports

Heavy or circular imports (e.g. `LlmClient`, `ChatSession`) are imported under **`if TYPE_CHECKING:`** at the top of the mixin modules so runtime import order stays unchanged but static analysis sees the types.

### 7. Dynamic attributes on events / worker glue

When attaching extra fields to objects (e.g. approval flows on events), the code uses **`setattr` / `getattr`** so the analyzer does not treat unknown attributes as errors—see tool-loop paths that set things like `query_override` on events ([`plugin/chatbot/tool_loop.py`](../../plugin/chatbot/tool_loop.py)).

### 8. Context and services

[`plugin/framework/i18n.py`](../../plugin/framework/i18n.py) uses **`cast(Any, ctx).getServiceManager()`** (or similar) because the UNO context type surface does not always expose what we need cleanly in stubs.

### 9. Targeted `# type: ignore` codes

Prefer **specific** ignore codes (`attr-defined`, `override`, `unresolved-import`, …) over blanket ignores. Reserve them for **pyuno/UNO boundaries**, third-party quirks, or legacy hotspots—not for silencing ordinary Python mistakes.

---

## Other recurring fixes (non-UNO)

- **`Protocol`** for mixin hosts (e.g. tool-loop mixins).
- **`TYPE_CHECKING`** + **`ruff`** `TC` rules for imports used only in hints.
- **Silent exception handling (`S110`, `S112`)**: Ruff flake8-bandit rules `S110` (`try`-`except`-`pass`) and `S112` (`try`-`except`-`continue`) are enforced on `plugin/`. Handlers should log at debug level, narrow the exception type, or include `# noqa: S110` / `# noqa: S112` with a reason (e.g. UNO disposal probe or logging self-failure).
- **Whitespace and blind raises (`W291`, `W292`, `W293`, `W391`, `B017`)**: Ruff rejects trailing whitespace, whitespace-only lines, a missing final newline, extra blank lines at end of file, and `pytest.raises(Exception)` with no `match=` or `as exc` check, across `plugin/`, `tests/` and `scripts/`. `W391` is a preview rule, so `[tool.ruff.lint]` sets `preview = true` with `explicit-preview-rules = true`; only preview rules named in `select` are enabled. `make typecheck` runs `ruff --fix` first, so the whitespace rules fix themselves; trailing spaces inside a string literal need an unsafe fix or a `# noqa: W291` after the closing quotes.
- **Explicit generics**: `list[str]`, `dict[str, Any]`, `str | None` instead of untyped collections.
- **`ToolBase` fields:** JSON Schema is `parameters: dict[str, Any] | None` and `get_parameters(...) -> dict[str, Any] | None`; UNO service names are `uno_services: list[str] | None`. Subclass annotations must match the live base (including specialized `*SpecialBase` mixins) so Pyright does not emit `reportIncompatibleVariableOverride`.
- **Narrowing**: `if x is not None` before use; avoid forcing the checker to assume values are defined.
- **`cast(Any, …)`** / **`cast(Iterable, …)`** where stubs are thin or generators are not inferred as iterable.
- **UNO interface overrides:** match stub parameter names exactly (e.g. `actionPerformed(self, rEvent)`) or **`ty`/pyright** report `invalid-method-override`.
- **Registry / service construction**: dynamic class registration may need small ignores where instantiation is reflection-like ([`plugin/framework/service.py`](../../plugin/framework/service.py)).
- **`threading.Lock | None` (and similar):** On Python before 3.13, `threading.Lock` is a factory (`builtin_function_or_method`), not a class — evaluating `Lock | None` at import time raises `TypeError` and can abort whole module loads (e.g. ChatbotModule → missing `librarian_onboarding`). Prefer **`from __future__ import annotations`** so PEP 604 unions are not evaluated at runtime (see [`plugin/chatbot/web_research.py`](../../plugin/chatbot/web_research.py)). Dev `.venv` is 3.13+ where `Lock` is a real type, so this bug is easy to miss locally; LibreOffice’s bundled Python is often older.

---

## Files touched (representative list from the cleanup)

Roughly **40+** files were edited; groupings below match the original tracking notes.

**Framework**

- [`plugin/framework/errors.py`](../../plugin/framework/errors.py), [`image_utils.py`](../../plugin/writer/images/image_utils.py), `legacy_ui.py`, [`logging.py`](../../plugin/framework/logging.py), [`service.py`](../../plugin/framework/service.py), [`settings_dialog.py`](../../plugin/chatbot/settings_dialog.py), [`smol_agent.py`](../../plugin/chatbot/smol_agent.py), [`tool.py`](../../plugin/framework/tool.py)

**Entry / backends**

- [`plugin/main.py`](../../plugin/main.py), [`plugin/acp/builtin.py`](../../plugin/acp/builtin.py)

**Calc**

- [`plugin/calc/analyzer.py`](../../plugin/calc/analyzer.py), [`error_detector.py`](../../plugin/calc/error_detector.py), [`formulas.py`](../../plugin/calc/formulas.py), [`inspector.py`](../../plugin/calc/inspector.py), [`editselection.py`](../../plugin/calc/editselection.py), [`manipulator.py`](../../plugin/calc/manipulator.py)

**Chatbot / sidebar**

- Panel, factory, wiring, resize, state machine, send handlers, tool loop, web research, history, audio paths, etc. under [`plugin/chatbot/`](../../plugin/chatbot/)

**Writer / HTTP / infra**

- Writer tools and format paths; HTTP client/errors; plus build/docs updates (`Makefile`, `AGENTS.md`, locales where relevant).

---

## Code examples (patterns from the old notes)

**Narrow ignores at UNO boundaries**

```python
obj.method_call()  # type: ignore[attr-defined]
```

**Explicit annotations where the body is still dynamic**

```python
def process_data(data: Any) -> Any:
    return data.process()  # type: ignore[no-any-return]
```

**Unions and optional values**

```python
variable: str | int | None = get_value()
if obj is not None:
    obj.method()
```

**Override compatibility with stubs**

```python
def actionPerformed(self, rEvent: ActionEvent) -> None:  # type: ignore[override]
    ...
```

(Prefer matching stub **parameter names** exactly so `ignore[override]` is unnecessary when possible.)

---

## Lessons learned

1. **Incremental fixes** (small batches + `ty check`) beat large single dumps.
2. **Many errors share one pattern** (especially overrides and `com.sun.star` imports).
3. **UNO needs explicit boundaries**: ignores and casts at pyuno edges, not scattered through pure Python logic.
4. **Keep stub names** for listeners/interfaces aligned with `types-unopy`.

---

## What developers should run

1. **`make fix-uno`** when `import uno` fails in the venv.
2. When adding features, follow the UNO patterns above, [Other recurring fixes](#other-recurring-fixes-non-uno), and—if you use Basedpyright—the **Basedpyright vs `ty` and mypy** section for strictness that may not show up in **`make ty`**.
