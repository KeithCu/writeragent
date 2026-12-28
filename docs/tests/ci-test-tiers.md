# Which tests run in PR CI and which at night

PR CI decides how long a patch waits, and stacked patches wait one after another. A slow test
costs every patch its run time, so PR CI keeps the quick tests and `nightly-uno.yml` runs the rest
on master at 07:00 UTC.

## Which tier a test belongs in

Put a new LibreOffice (UNO) test in **PR CI** (the default) when it checks everyday use of a
feature or pins a fixed bug, and takes under about 3 seconds alone.

Mark it **nightly** when it is slower than that, which usually means it

- runs many variants of one case (a matrix of apps, files, styles or modes),
- saves and reloads a file, or opens a new document, for each of several cases, or
- covers rare content that quicker tests of the same feature already come close to.

Every feature keeps at least one quick everyday test in PR CI. If the only test of a feature is
slow, split off a quick case for PR CI and mark the rest nightly.

```python
@native_test(nightly=True)   # nightly tier, 180 s watchdog instead of 30 s
@with_native_doc("writer")
def test_every_list_style_survives_a_reload_uno(ctx, doc): ...
```

A directory or file in which every test is nightly goes into `NIGHTLY_UNO_PATHS`
(`plugin/testing_runner.py`) instead, as `tests/edit_checks` does. A file whose tests are all
marked one by one fails in PR CI until it is listed there.

`make test-bot` uses the `pr` tier for both halves and skips the full round-trip pass, which the
nightly `roundtrip-full` job runs. Run one matrix op directly with
`WRITERAGENT_ROUNDTRIP_FULL=1 uno-probe.sh test_roundtrip_uno.py::<test>`. `PYTEST_TIER=all|nightly`
overrides only pytest, and `WRITERAGENT_UNO_TIER=all|nightly` overrides only isolated UNO tests.
Because `make test` calls `test-bot`, its pytest half also defaults to `pr`. Direct `uno-probe.sh`
and `make test-uno-full` runs use both tiers unless `WRITERAGENT_UNO_TIER` is set; `make pytest`
uses both unless `PYTEST_TIER` is set.
Release Verify runs both on Linux, macOS and Windows; the nightly workflow is Linux only.

**The check:** a PR-tier test that takes over 8 seconds in PR CI gets a "Slow PR test" warning on
the run's summary page. (Runners vary by about 2x, so the limit is above 3 seconds.) One that
takes over 30 seconds fails.

## Unit tests

Keep a new pytest test under a second. PR CI runs them on six workers.

Mark a slower one `@pytest.mark.nightly` when it covers code that hardly changes and quicker tests
of the same code stay in PR CI. That is mostly tests that start a real Python worker or wait for a
real time limit (`compute_service`, `scripting`). `make pytest` runs both tiers;
`make pytest PYTEST_TIER=nightly` runs only the marked ones, as the nightly workflow does. The nightly workflow also runs `tests/scripts/test_libreharper_coinstall.py` with `-m integration`, which builds fresh LibrePy and LibreHarper OXTs and loads both in one LibreOffice profile.

- Wait on an event or a condition, not on `time.sleep` or a real timeout.
- End a mocked response body: `response.read = io.BytesIO(raw).read`. A mock that returns the same
  bytes for ever is read until the size limit.
- A test that parses the source tree with `ast` should first skip files whose text cannot match.

## What PR CI runs

| Job | What it runs |
|---|---|
| `Test & Typecheck (<os>)` | Python 3.11 import check (`scripts/check_plugin_imports.py`), `make typecheck` with every checker, PR-tier unit tests (`make pytest PYTEST_TIER=pr`), Excel to Python round trip, script integration tests (non-Windows), LibrePy and LibreHarper packaging |
| `UNO Shard N/2 (<os>)` | PR-tier UNO tests; how they are split is in [uno-test-lifecycle.md](../framework/uno-test-lifecycle.md#ci-shards) |

The jobs run side by side, so the longest one sets the time. Setup is about 75 seconds of each.

## Coverage report

`make coverage` runs the same unit pytest selection as `make pytest` and writes an HTML report under `htmlcov/` for `plugin/` and `compute_service/`. `make coverage-all` runs that unit selection, then the PR-tier UNO tests with `--all --tier pr --workers 3`, combines the data, and writes the HTML and the `term-missing:skip-covered` table once from the combined data. It prints the unit-only total and the unit + UNO total. If a UNO worker leaves no data file, it still writes the HTML from the unit data and labels the report as unit only, with the missing worker named. There is no percentage gate. Vendored trees, generated `plugin/scripting/writeragent_api.py`, samples, and `plugin/tests` are omitted.

UNO tests measure plugin code that runs in the `plugin.testing_runner` process. Code that LibreOffice runs itself from the installed extension (sidebar clicks, live `=PY()` cells) and code that runs in Python child processes still shows as uncovered. Nightly-tier UNO tests, round-trip jobs, and edit checks are left out of `coverage-all`.

Local unit pytest took about 3:45 with six workers, and about 4:20 with the coverage report. PR CI still does not collect coverage because it adds about 35 seconds (15-17%) to the unit test step. `.github/workflows/coverage.yml` runs `make coverage-all` on a nightly schedule and on `workflow_dispatch`, then uploads the HTML report as an artifact.
