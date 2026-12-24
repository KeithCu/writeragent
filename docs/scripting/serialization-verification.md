# Serialization Formal Verification

**Goal:** Apply the formal verification approach from [`../framework/formal-verification.md`](../framework/formal-verification.md) to the split_grid serialization code in [`plugin/scripting/payload_codec.py`](../../plugin/scripting/payload_codec.py).

This is the reference implementation for Tier-0 (pure Python) contract + CrossHair verification in WriterAgent.

---

## Status (2026-08)

| Item | State |
|------|--------|
| `deal` contracts | Pack/unpack, policy helpers, envelope detectors (see list below) |
| Dev dependencies | `deal`, `crosshair-tool` in [`pyproject.toml`](../../pyproject.toml) |
| Release strip | [`scripts/strip_code.py`](../../scripts/strip_code.py) removes `@deal.*` decorators (keeps `deal_shim` imports) |
| Pytest hooks | [`tests/scripting/test_serialization_verification.py`](../../tests/scripting/test_serialization_verification.py), [`tests/scripting/test_payload_codec_policy_verification.py`](../../tests/scripting/test_payload_codec_policy_verification.py) |
| Makefile targets | `make verify` (`pytest tests/ -k verification`); `make crosshair-check` / `make crosshair-cover` on `payload_codec` |
| Status tracking | [`verification_status.json`](../../verification_status.json) (`modules.scripting.payload_codec.py`, status **partial**) |
| CI integration | Not yet wired (optional follow-up) |

**Functions with contracts (grouped):**

**Policy / shape**

1. `cell_count`
2. `should_use_binary_envelope`
3. `is_numeric_grid`
4. `wire_cell_count` (`# crosshair: off` — envelope proxy limits)
5. `grid_from_nested_list`
6. `envelope_column_kinds` (as decorated in module)

**Envelope detectors (public + private)**

7. `is_split_grid` / `_is_split_grid_envelope`
8. `is_multi_data` / `_is_multi_data_envelope`
9. `is_image_payload` / `_is_image_payload_envelope`
10. `is_dataframe_payload` / `_is_dataframe_envelope`
11. `is_calc_range_payload` / `_is_calc_range_envelope`
12. `_is_any_payload_envelope`

**Pack / unpack**

13. `_flatten_grid_to_components`
14. `host_pack_split_grid`
15. `host_pack_data`
16. `host_unpack_split_grid`
17. `host_unpack_data`
18. `child_unpack_split_grid`
19. `child_pack_split_grid`
20. `child_pack_result`

Several pack/unpack entry points keep `# crosshair: off` (engine limits on buffers/ndarrays/JSON). The envelope detectors and `is_numeric_grid` are off too, so `deal` and Hypothesis cover them. The full-module check covers `cell_count` and `should_use_binary_envelope`.

Round-trip oracles are validated in pytest, not as `@deal.ensure` (too expensive for CrossHair):

- **Host unpack:** semantic equality via `flatten_semantic_cells` — buffer NaN holes match Python `None` in the oracle (see [Blank vs NaN egress policy](../calc/py-data-shapes.md#empty-cells-vs-nan); host preserves `float('nan')` on unpack).
- **Child unpack (mixed grids, `strings` non-empty):** strict equality — ingress restores `None` for empty cells.
- **Child unpack (pure numeric, `strings` empty):** ndarray fast path; pytest checks non-`None` only.
- **multi_data:** `is_multi_data`, items length, `host_unpack_data` per-item semantic cells.

---

## Architecture

```mermaid
flowchart LR
  subgraph dev [Dev / CI]
    deal["deal contracts"]
    crosshair[CrossHair check]
    pytest[pytest invariants]
    deal --> crosshair
    deal --> pytest
  end
  subgraph release [Release OXT]
    strip[strip_code.py]
    lo[LibreOffice runtime]
    strip --> lo
  end
  dev --> strip
```

### Release no-ops (zero runtime cost in LibreOffice)

**Two-layer safety:**

1. **Guarded import** — production uses [`plugin/framework/deal_shim.py`](../../plugin/framework/deal_shim.py) (no-op when `deal` is missing). Source uses `from plugin.framework.deal_shim import deal`.
2. **Build-time stripping** — [`scripts/strip_code.py`](../../scripts/strip_code.py) removes `@deal.*` decorators from the production bundle (keeps `from plugin.framework.deal_shim import deal`). Tests in [`scripts/tests/test_strip_code.py`](../../scripts/tests/test_strip_code.py).

``make release`` and ``make release-verify`` run [`scripts/release_verify.py`](../../scripts/release_verify.py), running pytest against that stripped tree in a temp dir (typically ``/tmp``, not ``build/bundle``). The following UNO test runner (``plugin.testing_runner``) keeps cwd on that tree. Its ``PYTHONPATH`` is the stripped tree plus a scratch directory holding only ``scripts/lo_paths.py`` (plus LibreOffice's own entries on macOS), staged outside the tree so the runner still skips ``tests/scripts``; ``WRITERAGENT_PROJECT_ROOT`` still points at the checkout. The rest of ``scripts/`` and ``compute_service`` stay off that ``PYTHONPATH``. Contract tests that expect ``deal.PreContractError`` must also accept the body-guard outcome (return sentinel or ``TypeError``) or skip via ``deal_pre_present`` when the contract is the only guard (as in ``test_clamp_rejects_unknown_field``) via [`tests/harness/strip_bundle.py`](../../tests/harness/strip_bundle.py); ``deal_pre_present`` inspects the function's own source so a nearby comment mentioning ``@deal.pre`` does not look like the decorator survived. Logger ``.debug``/``.info`` assertions skip when those call sites are gone. Checkout ``make test-run`` still exercises the real deal wrappers and log lines. Tests that read ``Makefile``, ``scripts/``, ``.github/``, or ``extension/`` / ``extension-core/`` skip when those paths are absent from the stripped tree. CrossHair subprocess checks that need live ``@deal.pre`` (short ``WRITERAGENT_CROSSHAIR`` table) return early when the decorator is stripped. ``release_verify`` runs pytest in a single process (no xdist), so cross-test leaks show up there first. The bootstrap-isolation fixture restores event-bus subscriptions for that reason.

---

## Contract design

### Helpers

Shared predicates keep `@deal` lambdas short and CrossHair-friendly:

- `_deal_product_grid_ok(grid)` — empty, 1D, or 2D list/tuple (jagged 2D allowed; flatten raises `ValueError`)
- `_is_*_envelope` / public `is_*` — valid wire dict shapes for split_grid, multi_data, image, dataframe, calc_range
- `is_ndarray(obj)` — NumPy ndarray type check without importing NumPy at module load
- `_deal_return` / `_DEAL_RETURN` — keyword-only `result=` for CrossHair/deal ensure arity (see formal_verification §8.1 A)
- Collection emptiness in `@deal` bodies/ensures: `len(shape) > 0` / `len(grid) == 0`, not `bool(shape)` / `if grid:` (CrossHair `SymbolicBool` TypeError)
- Public envelope `is_*` keep `@deal.pre`/`@deal.post`; nested dict-shape posts use `inverse_ensure`. Private `_is_*` helpers are implementation (no duplicate ensure). `_deal_wire_dict_ok` is total on the pytest/production table: a plain dict larger than `DEAL_MAX_SHAPE_DIM` is not an envelope (`is_*` returns False; `host_unpack_data` accepts it). `host_unpack_data` is total on that profile, so a datetime, a long string, or a non-envelope comes back from the body. The CrossHair table keeps the shallow key-count cap. compute_service installs deal, so a raising pre there is a production crash (`PreContractError` is an `AssertionError`). Product pack/grid/`cell_count` dims follow Calc `DEAL_MAX_ROW_INDEX` / `DEAL_MAX_COL_INDEX` so live `=PY` ranges fit. `min_cells` on the pytest profile is a cell-count threshold up to `DEAL_MAX_ROW_INDEX + 1`, not `DEAL_MAX_SHAPE_DIM` (a side length; 256 rejected `scripts/bench_serialization.py --min-cells 1000`). CrossHair keeps the shape-dim cap. `envelope_column_kinds` uses that same column cap (`DEAL_MAX_COL_INDEX + 1`), not `DEAL_MAX_SHAPE_DIM`, so a wide sheet that packs also unpacks. CrossHair helpers stay on the short table.

### Key invariants encoded

- Envelope detectors return `bool`; if `True`, payload tag and required fields match production rules. Shape extents are non-negative `int`s, not `bool` (`True` is an `int` subclass)
- `strings` dict keys are integers; values are strings. Ingress keys that `int()` to the same index (`1` and `"1"`) raise `ValueError`. Egress `wire_str_key` is the same hard error: mixed int/str keys are not renamed
- `float()` `OverflowError` is stored as text, matching Cython `_flatten_cell`. That covers a huge `Fraction` and a plain `int` such as `10**400` (the int branches used to raise, and under deal that became `RaisesContractError`). Integers `float()` accepts stay in the buffer, including values past the 53-bit mantissa. A NumPy complex scalar (`dtype.kind == "c"`, including `complex64` / `clongdouble`, which are not builtin `complex`) is text too: `float()` keeps only the real part. Builtin `complex` was already text. `np.full(..., dtype=object)` often unboxes `complex128` to builtin `complex` before pack; an object array that still holds the NumPy scalar hits the same helper
- An unknown dtype kind that `float()` accepts (for example kind `"O"`) is a float column on the pure-Python and Cython packers. A text cell earlier in the row does not stringify it. Unicode (`np.str_`) stays text
- An `int` subclass with no dtype (`enum.IntEnum`, `enum.IntFlag`, or a class whose `__name__` does not start with `int` or `uint`) is column kind `"int"` on the pure-Python packer and on Cython `PyLong_Check`. It used to be `"float"` only on the pure path, so the restored host cell was `float` or `int` depending on whether the accelerator loaded. Unpack restores a builtin `int`, not the subclass. `Decimal` and `Fraction` stay `"float"`. The name heuristic for a non-int object whose name starts with `int` is unchanged
- A 2D row that is not a list or tuple raises `ValueError` on pack, `is_numeric_grid`, and `wire_cell_count`. The release path used to raise `TypeError` from `len()` or `list(row)`. Deal's pre hides that grid on `is_numeric_grid`; `wire_cell_count` has no such pre
- A split_grid envelope must carry `buffer` bytes; `_decode_split_grid_buffer` accepts `bytes` only, and a `bytearray` or `memoryview` raises `TypeError`. `is_split_grid`'s deal pre also rejects those types, but a release OXT strips deal, so the helper check is what a direct caller hits. An envelope with only a `b64` string is not a split_grid.
- A numeric `split_grid` with mixed `column_kinds` (int next to float, or a bool column next to an int column, empty `strings`) stays float64 in the child. Per-column Python types are restored on the host. The child casts only when every column is the same kind. `=PY()` therefore sees `1.0` where host unpack restores `True` (`data[0, 1] is True` only on the host). One column that mixes bool and int packs as kind `"int"`: split_grid host and child turn `True` into `1`. `force="never"` keeps `True`. The A/B oracle compares with `==` (`True == 1`), so this is pinned by an explicit `type` test
- The row-count split_grid shortcut in `host_pack_data` requires a non-empty first row. Zero-width rows use `cell_count`
- `column_kinds` length matches column count
- Buffer byte length is a multiple of `_FLOAT64_BYTES` (8, one float64 cell)
- A dataframe whose `data` is an ndarray counts as `data.size` cells. The old arm treated every non-list as one cell, so `describe_wire_value` logged `cells~1`
- `host_unpack_data` keeps unrecognized dataframe keys (shallow copy, then replaces `data`). Rebuilding only `__wa_payload__` / `columns` / `data` used to drop them. `calc_range` uses the same shallow copy; rebuilding only `__wa_payload__` / `shape` / `data` / `address` used to drop other fields
- A pure-float child ndarray, and a mixed-kind numeric grid with no strings, is the read-only `np.frombuffer` view. Uniform int and bool columns are writable because `astype` and `==` allocate. Do not `.copy()` the float path
- A rectangular tuple-of-tuples egresses as a list-of-lists. `host_unpack_data` restores a tuple only when that container is still a tuple on the wire
- DataFrame and Series object/extension bodies under `BINARY_MIN_CELLS` go through `to_wire` (depth 64) before `child_pack_result`, same as the container arm.
- A bare object ndarray does too: `to_wire` coerces `tolist()` before pack. Under the threshold, `np.int64` / `datetime` / `Decimal` / `Fraction` cells are converted to leaves before the pickle boundary; at or above it, split_grid already succeeded
- timedelta64 arrays and `np.timedelta64` scalars become fractional days before pack. `to_wire` (depth 64) coerces them before pack. Rank 3+ converts one plane at a time. Direct `child_pack_result` on a timedelta64 ndarray still raises
- A rectangular list whose cells are lists or tuples is packed element-wise. The outer shape used to qualify as one split_grid and stringify each inner row (`"[0]"`) once the cell count reached `BINARY_MIN_CELLS`
- `wire_cell_count` stops at `_MAX_UNPACK_DEPTH` and raises `ValueError`. A self-referential `multi_data` used to raise `RecursionError`. `describe_wire_value` catches that and logs `cells=?` so the summary cannot replace the caller's exception
- When `strings == {}`, child unpack returns ndarray (pytest); when strings present, returns list (`@deal.ensure` on `child_unpack_split_grid`)
- Jagged 2D grids raise `ValueError` via `@deal.raises` on `_flatten_grid_to_components`. `host_pack_data` below the threshold, and `force="never"`, returns that jagged list from `grid_from_nested_list` and does not call flatten
- Zero-cell `split_grid` envelopes (`nrows * ncols == 0`) have no buffer to bound their shape; `_split_grid_dims` caps empty extents to a Calc sheet (`nrows <= DEAL_MAX_ROW_INDEX + 1`, `ncols <= DEAL_MAX_COL_INDEX + 1`) and raises `ValueError` in both `host_unpack_split_grid` and `child_unpack_split_grid`
- `find_image_payloads` and `strip_image_payloads` apply the same depth test: both check for an image envelope before `_depth > _MAX_IMAGE_DEPTH`, so an image reached at the cap is found and replaced together while containers past the cap are not descended. `is_only_image_payloads` counts depth the same way (a `multi_data` envelope is one level, its `items` list the next) and returns `False` as soon as it meets a container it is already inside
- `to_wire` walks a `calc_range`-shaped dict like any other dict (cycle check, depth cap, cell conversion) instead of returning it unchanged
- Lists and tuples holding `bytes` or `bytearray` stay plain sequences instead of packing as `split_grid`, so numeric-looking bytes (such as `b"1.5"`) are not parsed into numbers above `BINARY_MIN_CELLS`

### Dispatch wrappers

`host_pack_data` and `child_pack_result` use **minimal** pre/post contracts. Branch-specific guarantees (ndarray vs list vs split_grid dict) live in pytest oracles.

Functions with keyword-only parameters use `@deal.pre(lambda arg, *_, **__: ...)` to avoid Deal/CrossHair `TypeError` on default-arg forwarding.

---

## Workflow

### Local verification

```bash
# Runtime invariant tests (verification keyword; includes serialization + policy)
make verify
# Or targeted:
pytest tests/scripting/test_serialization_verification.py \
    tests/scripting/test_payload_codec_policy_verification.py -m "not slow" -q

# CrossHair on full module (slow; correctness over speed)
make crosshair-check
make crosshair-cover

# All deal-instrumented plugin modules (multi-hour; tees build/crosshair-check-all.log)
make crosshair-check-all

# Or pipe manually
crosshair check -v --report_all plugin/scripting/payload_codec.py 2>&1 \
    | python scripts/crosshair_stream.py check
```

**Targeting:** use fully-qualified function names or a file path. There is no `--include` flag in current CrossHair; contracts are auto-discovered from `deal` (no `--contracts` flag needed).

### Interpreting CrossHair output

| Message | Command | Meaning |
|---------|---------|---------|
| `Confirmed over all paths` | `check` | Condition proven for explored paths |
| `Not confirmed` | `check` | No counterexample found, but not proven (common for complex ensures) |
| `Unable to meet precondition` | `check` | CrossHair could not synthesize valid inputs (e.g. ndarray for `child_pack_split_grid`) |
| `: error:` | `check` | **Counterexample** — contract violation; must fix |
| `host_pack_split_grid([])` | `cover` | **Example call** — input that added coverage; not an correctness assertion |
| `payload_codec child_unpack ... failed` | `cover` | **Exploration noise** — bad input hit your log/except path; normal during fuzzing |
| Traceback at end | `cover` | **Fatal** — CrossHair crashed (often type-hint limits); not a contract failure |

Full **`cover`** semantics (examples vs noise vs fatals, pytest workflow): [`../framework/formal-verification.md`](../framework/formal-verification.md) § CrossHair `cover`.

The pytest CrossHair hook fails on `: error:` lines (counterexamples), a non-zero exit, `Unable to meet precondition` and `contain no checkable functions`. It does not fail on `Not confirmed`.

**Live dashboard:** pipe ``crosshair -v`` through the formatter (see [`../framework/formal-verification.md`](../framework/formal-verification.md)):

```bash
crosshair check -v --report_all plugin/scripting/payload_codec.py 2>&1 \
    | python scripts/crosshair_stream.py check
make verify
make crosshair-check
```

### Existing test coverage

[`tests/scripting/test_serialization_ab.py`](../../tests/scripting/test_serialization_ab.py) is the expanded A/B round-trip suite (in default `make test`): ~50 named fixture grids (including cases from [`serialization_cases.py`](../../tests/calc/serialization_cases.py)), **always vs `force="never"`** parity (split_grid vs nested list), codec decode and real venv worker round-trips via [`PythonWorkerManager`](../../plugin/scripting/venv_worker.py) (child: [`venv/worker_harness.py`](../../plugin/scripting/venv/worker_harness.py)), and Hypothesis fuzzing on small rectangular grids (≤10 cells; cell-type and shape variety, not size — threshold and large-grid coverage lives in the named fixtures). Default Hypothesis counts are light (100/80/50 examples). **`make test-serialization-ab`**, **`make vhs`**, and **`make slowtests`** set `WRITERAGENT_SERIALIZATION_EXTENSIVE=1` for deep fuzz (1000/800/500). **`make slowtests`** runs each slow slice once: contracts/CrossHair + A/B fixtures (no Hypothesis), then Hypothesis via **`make vhs`**. **`make test-serialization-ab`** runs the full A/B file including Hypothesis in one shot. Shared helpers live in [`serialization_ab_support.py`](../../tests/scripting/serialization_ab_support.py); manual runs: `python scripts/run_serialization_ab.py --list`. Formal contract/CrossHair checks: [`test_serialization_verification.py`](../../tests/scripting/test_serialization_verification.py) and [`test_payload_codec_policy_verification.py`](../../tests/scripting/test_payload_codec_policy_verification.py) (detectors + policy).

[`tests/scripting/test_payload_codec.py`](../../tests/scripting/test_payload_codec.py) covers unit edge cases. Verification tests complement these with formal contracts and optional concolic search.

---

## Known gaps

- **Envelope detector contracts: shipped.** `@deal` + Hypothesis oracles for `is_split_grid` / `is_multi_data` / image / dataframe / calc_range live in this module and [`tests/scripting/test_payload_codec_policy_verification.py`](../../tests/scripting/test_payload_codec_policy_verification.py). Remaining work below is pack/unpack CrossHair / CI only.
- Most `@deal.ensure` conditions report `Not confirmed` — expected for complex serialization logic; no counterexamples found to date.
- `child_pack_split_grid` pre may report `Unable to meet precondition` when CrossHair cannot synthesize ndarrays.
- Pack/unpack entry points and the envelope detectors are often `# crosshair: off`.
- Round-trip and branch-specific oracles remain in pytest, not `@deal.ensure`.
- CI matrix entry not yet added.
- Status remains **partial** until a clear bar is defined for pack/unpack CrossHair offs.

---

## Next steps

1. Optional CI job running `make verify` (or the two serialization verification files) on a schedule or PR label.
2. Broader Tier-0 / FSM coverage: remaining **partial** entries in [`verification_status.json`](../../verification_status.json) — see [`../framework/formal-verification.md`](../framework/formal-verification.md) Phase 6/7.
3. Optional: `make crosshair-cover` harvest → pytest oracles for new edge inputs.
4. Consider `scripts/update_verification_status.py` to refresh [`verification_status.json`](../../verification_status.json) after CrossHair runs.

---

## Why this module is high value

- Pure Tier 0 logic (no UNO)
- Complex numeric + mixed-type handling with subtle edge cases
- Strong existing test coverage
- Performance-critical path for `=PYTHON()` and chat tools
- Mistakes affect both Calc and LLM observation quality

## Open

- `[eng S few]` Optional CI job running `make verify` (or the two serialization verification files) on a schedule or PR label. (§ Next steps)
- `[eng M few]` Define a clear bar for the pack/unpack `# crosshair: off` entry points so `payload_codec` verification status can move from partial. (§ Known gaps)
- `[eng S few]` Harvest `make crosshair-cover` examples into pytest oracles for new edge inputs. (§ Next steps)
- `[eng S few]` Script to refresh `verification_status.json` after CrossHair runs. (§ Next steps)
- `[eng S few]` Verify Cython `_flatten_cell` handling of `bytes` (`[4545]`), and fix `envelope_column_kinds` raising `PreContractError` under pytest for wide grids (`[4560]`).
