# Python Compute Service

Standalone HTTP service for Collabora Online / Collabora Office `=PY()` formulas.
coolwsd POSTs to `/v1/execute`; this process runs sandboxed Python and returns
JSON results. **It does not read `writeragent.json`.**

**Both ingress formats are supported now** (dispatch on `Content-Type`). Merged Collabora posts the single JSON object; `multipart/form-data` is the preferred wire, and peel is transitional and goes away when Collabora sends multipart. See [What Collabora sends](#what-collabora-sends) and [HTTP ingress: peel vs multipart](#http-ingress-peel-vs-multipart).

## Quick start

Collabora Online admins: see [Production / Collabora Online](#production--collabora-online).

```bash
./compute_service/start.sh
# or
python compute_service/server.py --host 127.0.0.1 --port 8000
```

- `GET /health` → `{"status":"healthy","service":"python-compute","version":"{version}"}` (no auth required)
- `POST /v1/execute[?session_id={id}]` — `application/json` (peel one object) **or** `multipart/form-data` (`meta` + raw `code` + optional `init_script` + optional `data`). Same execute fields; same egress. Peel is the transitional wire; multipart is the preferred wire.
  Optional `calc_settings` (a JSON object: top-level key on the JSON body, or a `meta` key on multipart) is the document's settings block ([what it holds](../docs/calc/spreadsheet-to-python-import.md#the-document-settings-block)); without it the `calc.*` helpers use Calc's defaults. Merged Collabora does not send it yet.
  (`init_script` runs **once** per worker. Later cells are seeded from that namespace. Shared uses one key, `{session_id}:init`, so a changed script replaces the snapshot. Isolated keys on a hash of the script, so a changed script is a new key; old isolated snapshots stay until a per-worker LRU of 32 or the `max_tasks` recycle drops them. A shared request without a non-empty `init_script` drops a previous `{session_id}:init` and the shared namespace it seeded, so removing `PythonInitScript` recalculates against a clean namespace.)
- `POST /v1/session/reset?session_id={id}` — optional `{ "id?" }` → `{ "id?", "status": "ok" }`. Query-only `session_id`. Idempotent: unknown / already-gone is still `ok`. Merged Collabora does not call it yet, see [What Collabora sends](#what-collabora-sends).
- `POST /v1/session/sync?session_id={id}` and `POST /v1/session/results?session_id={id}` — geometric session: per-workbook cell mirror and long-polled sequential row-major pass runner (JSON only; query-only `session_id`).
- Docker (hardened run flags): `./compute_service/start-docker.sh` — see **Production / Collabora Online** below.

---

## Install

The compute service image is published to GitHub Container Registry (GHCR) at `ghcr.io/keithcu/writeragent-compute` upon release or manually via the [Compute image](https://github.com/KeithCu/writeragent/actions/workflows/compute-image.yml) workflow (`workflow_dispatch`).

### 1. Prebuilt image from GHCR

Pull the prebuilt image:

```bash
docker pull ghcr.io/keithcu/writeragent-compute:latest
```

Run with Collabora-oriented hardening flags matching `start-docker.sh` (loopback only on port 8000, read-only root, dropped capabilities, non-root user, memory limits):

```bash
docker run --rm --init \
  -p 127.0.0.1:8000:8000 \
  --read-only \
  --tmpfs /tmp:rw,size=64m,mode=1777 \
  --memory=1g --memory-swap=1g \
  --cpus=1 --pids-limit=256 \
  --security-opt no-new-privileges \
  --cap-drop ALL \
  --user "$(id -u):$(id -g)" \
  -v /path/to/key_file:/run/secrets/python_compute_api_key:ro \
  -e PYTHON_COMPUTE_API_KEY_FILE=/run/secrets/python_compute_api_key \
  ghcr.io/keithcu/writeragent-compute:latest
```

If you have the repository cloned, you can also run the prebuilt image with `start-docker.sh`:

```bash
PYTHON_COMPUTE_IMAGE=ghcr.io/keithcu/writeragent-compute:latest \
PYTHON_COMPUTE_API_KEY="your-secret-key" \
./compute_service/start-docker.sh
```

### 2. From source

Clone the repository and build the compute runtime bundle:

```bash
git clone https://github.com/KeithCu/writeragent.git
cd writeragent

# Build the runtime bundle in build/bundle-compute/ (scripts/build_compute_bundle.py):
make build-compute

# Build the container image and run with hardened flags:
PYTHON_COMPUTE_API_KEY="your-secret-key" ./compute_service/start-docker.sh
# or using an API key file:
PYTHON_COMPUTE_API_KEY_FILE=/path/to/key ./compute_service/start-docker.sh
```

---

## API & Wire Protocol

**`"id"` is not `session_id`.** The two fields identify different things:

- `"id"` is an optional correlation ID for one request, sent in the JSON body on `/v1/execute` and the JSON-only `/v1/session/*` routes (reset, sync, results), or in the multipart `meta` part on `/v1/execute` and `/v1/vision`. The service writes it to its log and echoes it in the reply so the caller can match replies to requests. It never selects a session.
- `?session_id=` is a URL query parameter that identifies the workbook session, so every request for one workbook carries the same value. It is optional on `/v1/execute` (omitted means isolated), required on the `/v1/session/*` endpoints, and not used by `/v1/vision`.

### 1. Health Endpoint (`GET /health`)

Unauthenticated health probe suitable for Kubernetes/Docker liveness and readiness checks.
Always unauthenticated even when Bearer authentication is configured for execution.
`version` is `compute_service.__version__`, the compute service package version.

- **Request**: `GET /health`
- **Response**: `200 OK`
  ```json
  {
    "status": "healthy",
    "service": "python-compute",
    "version": "{compute_service.__version__}"
  }
  ```

### 2. Execution Endpoint (`POST /v1/execute[?session_id={id}]`)

Evaluates sandboxed Python code and emits kit-safe dumb JSON (`allow_nan=False`, `NaN`/`Inf` → `null`, lone surrogates → U+FFFD).

- **Sticky routing via URL query parameter**: Stateful (shared) execution is selected by a non-empty `session_id` query parameter (`POST /v1/execute?session_id={id}`). Omitted `session_id` is one-shot isolated. After each isolated cell the worker restores `decimal` context, `DefaultContext`, `BasicContext`, and `ExtendedContext` fields, `warnings.filters`, and `calendar.firstweekday()`, plus pandas options, matplotlib `rcParams`, numpy error/print/buffer/errcall settings, `scipy.special` error settings, and scikit-learn config when those libraries are imported, so one cell's settings do not reach the next isolated cell. Shared sessions (and an initialization script run by a shared session) keep those settings in the process, where other workbooks' isolated cells can see them. An isolated workbook's initialization script settings apply only to that workbook's isolated cells and are restored afterward (including when initialization fails). Leftover `mode` in JSON or multipart `meta` is ignored (kits may still send `mode: "isolated"`). Query-only `session_id` lets Layer 7 routers, ingress proxies, and load balancers route stickily without buffering and parsing JSON request bodies:
  - **HAProxy**: `balance url_param session_id`
  - **NGINX**: `hash $arg_session_id consistent;`
  - **Envoy**: `hash_policy: [query_parameter: { name: "session_id" }]`
  - **AWS ALB**: Query string routing conditions on `session_id`.

See **[HTTP ingress: peel vs multipart](#http-ingress-peel-vs-multipart)** for both
request shapes, why multipart exists, and the plan to retire peel.

- **Success Response (`200 OK`)**:
  ```json
  {
    "id": "req-123",
    "status": "ok",
    "result": 60.0,
    "stdout": ""
  }
  ```
  *(If Matplotlib plots are generated, they are returned in `images: [{"format": "png", "data_b64": "..."}]` by default — the first entry of `images.formats` (`png`, `jpeg`, `webp`). Collabora's add-in refuses WebP as well as SVG, so neither should be first in the list. [`json_egress.py`](json_egress.py) falls back to `png` only when a payload omits `format`.)*

- **Result shapes the kit shows**:
  - `result` is a scalar, a list, or a list of rows.
  - A DataFrame or named Series arrives as rows with the header row first, the same grid desktop `=PY()` spills.
  - Dates, datetimes, Timestamps and `datetime64` arrive as ISO 8601 text (a time zone is dropped and the wall time kept). Times are `HH:MM:SS`, durations a fraction of a day, and `NaT` is null. The text stays text in Calc; real Calc dates need a Core type hint and are not done.
  - Sets and frozensets arrive as JSON arrays (sorted when elements are mutually orderable, otherwise iteration order). `bytes`, `bytearray`, and `complex` arrive as Python `str()` text, matching desktop `=PY()`.
  - A dict result stays a JSON object, which the kit shows as `#VALUE!`.

- **Evaluation Error Response (`200 OK`)**:
  Evaluation errors (e.g. `SyntaxError`, `ZeroDivisionError`, unauthorized imports) return `200 OK` with `status: "error"` so HTTP transport is distinguished from evaluated code errors.

  Parse or policy error (no `traceback` key):
  ```json
  {
    "id": "req-123",
    "status": "error",
    "error": "Code parsing failed on line 1 due to: SyntaxError: '(' was never closed\nresult = (1,\n         ^",
    "stdout": ""
  }
  ```

  Runtime user error (`traceback` carries user frames only):
  ```json
  {
    "id": "req-124",
    "status": "error",
    "error": "Code execution failed at line 4, in 'result = f(2)' due to: ZeroDivisionError: division by zero",
    "stdout": "",
    "traceback": "Traceback (most recent call last):\n  File \"<sandbox>\", line 4, in <module>\n    result = f(2)\n  File \"<sandbox>\", line 2, in f\n    return x / 0\nZeroDivisionError: division by zero"
  }
  ```

  `traceback` appears when user code raised while running or ran out of time (`EXECUTION_TIMEOUT`; the innermost frame is the line that was running). It lists only user frames in CPython layout, with file labels `<sandbox>` (this request's code), `<init script>`, `<wa.scripts.IDENT>` / `<wa.doc.IDENT>` (named libraries, where `IDENT` comes from `python_identifier_from_script_name`), and `<earlier cell>` (a function defined by an earlier run in a shared session). Chained exceptions print oldest first with CPython's two connector lines (`The above exception was the direct cause of the following exception:` and `During handling of the above exception, another exception occurred:`), and library-internal exceptions without user frames are left out unless the script names one in `raise … from`; one without user frames prints as its single message line. Lambdas appear as `<lambda>` and generator expressions as `<genexpr>`; list, set, and dict comprehensions add no frame, as in CPython 3.12+. Line numbers count from each label's source (a named library counts as loaded, which drops comments and omitted top-level expressions). Recursion is collapsed (`[Previous line repeated N more times]`), and it never contains a server path. It is absent for parse errors, imports refused before running, `SystemExit`/`KeyboardInterrupt`, unserialisable results, worker faults, and a timeout raised before any user statement was recorded. On the thread-pool fallback path (Windows or a non-main thread), a timeout's frames are the statements running when the budget ended, without `<lambda>` or `<genexpr>` frames or chained exceptions; they are absent only when the worker finished at that same moment.

- **Session Reset on Lost Kernel (`session_reset: true`)**:
  `session_reset` is set when this call's process had to create the namespace and the pool already had a row for that id (crash, idle eviction, recycle respawn). A brand-new id creates a namespace and does not set the flag. A call that never reaches the child leaves the row in place, so a later call that does run still sets the flag. There is no marker list; a stale row is dropped once it has been stale for `idle_worker_ttl_sec`. Stale rows are not live sessions and do not pin recycle or idle-eviction. Idle eviction itself is unchanged from A: the worker dies, the rows stay stale, the next sticky call reports the flag:
  ```json
  {
    "id": "req-123",
    "status": "ok",
    "result": 42.0,
    "session_reset": true
  }
  ```
  A `413 RESULT_TOO_LARGE` body can carry the flag too, because the cell ran before its result was found too large. The flag signals to the caller (e.g. coolwsd or spreadsheet runtime) that prior kernel variables were lost and initialization scripts or antecedent cells may need to be re-evaluated.

#### HTTP ingress: peel vs multipart

Both formats work **now**. Dispatch is strictly `Content-Type`.

| `Content-Type` | Body | Host does | Role |
|----------------|------|-----------|------|
| `application/json` (or missing) | One JSON object `{id?, code, data?, mode?, timeout_ms?, init_script?}` | Peel small keys; **forward the raw `data` value bytes** (no `json.loads` of the grid) | What merged Collabora sends; transitional. The walker/peel exists so we do not deserialize the nested grid. |
| `multipart/form-data` (or other `multipart/*`) | Parts: `meta` (`application/json`: `id?`, `mode?`, `timeout_ms?`), `code` (raw UTF-8), optional `init_script` (raw UTF-8), optional `data` (raw JSON bytes) | Boundary-scan. `json.loads` **meta only** (64 KiB cap). Byte-cap and UTF-8-decode `code` and `init_script`. **Forward `data` bytes untouched** | **Preferred kit↔compute shape.** Control JSON, source, and the grid are separate MIME parts. |

`session_id` stays on the URL (`?session_id=...`) and selects shared vs isolated — not in the request body (`meta` or the peel object). Reserved namespaces (ending with `:init` or starting with `isolated:`) are rejected with `400 Bad Request`. `mode` in the body is legacy noise and is not validated.

**Why multipart:** cleaner framing (tiny control JSON vs source vs the grid blob). No custom JSON walker, and no JSON unescape of formula source on the HTTP host. Same “forward bytes, don’t re-serialize” win for the grid. That is the long-term wire we want between kit and this service.

**Multipart subset** (kit↔compute, not a general MIME stack): named parts only (`meta`, `code`, `init_script`, `data`), any order. Delimiters are `--` + the `Content-Type` boundary, at the start of the body or after a linebreak; the introducing linebreak is not part of the body (CRLF or LF). Preamble and epilogue are ignored. `Content-Transfer-Encoding` may be omitted, `7bit`, `8bit`, or `binary`. `base64` and `quoted-printable` are rejected so the host never decodes a payload. `meta` must not contain `code`, `data`, `data_json`, or `init_script`. The encoder picks a boundary that does not occur in any part body.

**Migration:** Both work until Collabora's multipart change merges ([What Collabora sends](#what-collabora-sends)). Then delete the single-JSON peel (the walker). Peel is **transitional**, not the forever design.

**Unchanged either way:** worker dumps kit JSON once (`result_json`); the HTTP host forwards those bytes (no host re-`dumps` of a large result). LibrePy desktop `=PY()` stays Pickle5 + `split_grid` both ways and never uses this HTTP hop.

#### What Collabora sends

Status on 2026-11-24. Merged: Gerrit 8122 (AddIn) and 8123 (coolwsd). Everything in the third column is an open change. Other sections describe what this service accepts; only this table says what Collabora does.

| | Merged Collabora | Open Gerrit change |
|---|---|---|
| Request body | `application/json`: `id`, `code`, `mode: "isolated"`, optional `data` | 19188: `multipart/form-data`, `meta` (`id`, `timeout_ms`), `code`, optional `data`; no `mode` |
| Session | none, every cell is isolated | 21275: `?session_id=` when `security.python_compute.session` selects a shared session |
| Session reset | not called | 21275: on Reset Python Session and document close |
| Init script | not sent | 21287: `init_script` part while the document has a non-empty `PythonInitScript`, in every session mode |
| 1×N and N×1 ranges | flat list; as the only argument, each cell arrives as its own 1×1 input ([several arguments](../docs/calc/py-data-shapes.md)) | 21281: always a list of rows, `[[1,2,3]]` is (1,3) and `[[1],[2],[3]]` is (3,1) |
| Image-only result | the text `Image generated (plot insert not supported yet)` | 21132: plots drawn in the cell as PNG/JPEG; WebP and SVG are refused by the add-in. The cell value is empty |

### 3. Session Reset Endpoint (`POST /v1/session/reset?session_id={id}`)

Drops the shared sandbox and init companion for one workbook kernel. Reuses `FormulaPool.reset_session` → worker `action: reset_session` → LibrePy `reset_sandbox_session` (no second reset path).

Intended caller is coolwsd: Reset Python Session and document close ([not merged yet](#what-collabora-sends)).

- **Request body** (optional; empty body is fine):
  ```json
  { "id": "corr-1" }
  ```
  `id` is a correlation echo only. It is not a session identifier.
- **Success (`200 OK`)** — **idempotent**: unknown / already-gone still `ok`:
  ```json
  { "id": "corr-1", "status": "ok" }
  ```
- **Errors:** `400` missing/empty query `session_id`, `session_id` in the JSON body, or reserved `session_id`; `401` auth (case-insensitive Bearer); worker reset failure → `{ "id?", "status": "error", "error": "..." }` with HTTP `500`; worker lease or session-gate timeout → `{ "id?", "status": "error", "code": "WORKER_POOL_BUSY", "error": "..." }` with HTTP `503`.
- The supervisor drops its session map only when the worker reset returns `status: ok`. A failed reset is logged and the map stays: that process may still hold the namespace. Forgetting the id would make the next sticky cell look new on a kernel that is not empty.
- Idle worker TTL (`idle_worker_ttl_sec`) is the safety net if reset is missed: once the worker sits idle past that timeout, the process is terminated and its sessions die with it.
- **Budget:** waits up to `max_timeout_sec` for the in-flight cell (session gate) and for the worker (lease); a miss is `503 WORKER_POOL_BUSY` and the session map stays. The coolwsd reset caller in Gerrit 21275 uses `security.python_compute.timeout_secs`, so by default it stops listening at 60 s while the service still completes the reset when the cell ends.

### 4. Vision & OCR Endpoint (`POST /v1/vision`)

Evaluates heavy document/image OCR and layout structure extraction in a dedicated, isolated worker subprocess pool. Requests use `multipart/form-data`. `meta` is a JSON part (`id`, `helper`, `timeout_ms`, `params`). A JSON body is `400` with `Invalid vision body`. Including `image` or `image_b64` inside `meta` is `400`.

**Image source (exactly one):**

| Send the image as | How | Notes |
| :--- | :--- | :--- |
| Uploaded bytes | `image` part, `Content-Type: application/octet-stream` | An empty part counts as not sent |
| Server file path | `"file_path"` in `meta` | Must be under `ocr.allow_paths` (default deny). A blank or whitespace-only path counts as not sent |

Neither is `400` `MISSING_IMAGE_SOURCE` (not sent to the worker). Both is `400` `INVALID_REQUEST`.

- **Example: uploaded image**:
  - `meta` part (`application/json`):
    ```json
    {
      "id": "ocr-123",
      "helper": "extract_text",
      "params": {
        "engine": "docling",
        "fallback": true
      },
      "timeout_ms": 60000
    }
    ```
  - `image` part (`application/octet-stream`): `{raw binary image bytes}`

- **Example: server file path** — denied unless the resolved path is under `ocr.allow_paths` (default deny). The worker opens the file and checks the opened path against the same prefix list. On Linux that is `/proc/self/fd` for the descriptor, so a symlink swapped in after the name check cannot leave the allowlist. macOS and Windows have no `/proc`, so those platforms realpath the path that was opened (a swap that landed before `open` returns is still rejected). An authenticated client cannot read an arbitrary file. Files larger than `max_body_bytes` return HTTP 413 with `FILE_TOO_LARGE`. A missing file, a directory, or a read error on a path that was sent returns HTTP 400 (`FILE_NOT_FOUND`, `NOT_A_FILE`, `FILE_READ_ERROR`). `INVALID_FILE_PATH` is the worker's rejection of a non-string or empty path if one reaches `read_allowlisted_file`:
  - `meta` part (`application/json`):
    ```json
    {
      "id": "ocr-124",
      "helper": "extract_structure",
      "file_path": "/shared/scans/invoice_2026.png",
      "params": {
        "quality": "accurate"
      },
      "timeout_ms": 60000
    }
    ```

- **Supported Helpers**:
  - `extract_text`: Extracts clean plaintext or Markdown from the image using Docling (or PaddleOCR fallback).
  - `extract_structure`: Extracts structured document hierarchy, table grids, and formatted sections.

- **Success Response (`200 OK`)**:
  ```json
  {
    "id": "ocr-123",
    "status": "ok",
    "helper": "extract_text",
    "html": "<p>Extracted text content...</p>",
    "full_text": "Extracted text content...",
    "regions": [
      { "box": [10, 20, 200, 30], "text": "Extracted text content...", "confidence": 0.0 }
    ],
    "tables": [],
    "metrics": {
      "engine": "docling",
      "ocr_backend": "rapidocr",
      "input_format": "image",
      "line_count": 1,
      "table_count": 0
    },
    "warnings": []
  }
  ```

- **Errors & permits:** `/v1/vision` uses its own permit pool (`vision_permits = ocr_workers * 2`) and dedicated listener headroom so waiting OCR requests never starve formula endpoints. When all vision permits are held, the next request immediately returns `503 VISION_POOL_BUSY` with `Retry-After: 1` instead of waiting on a listener. A request with a permit waits for its OCR worker up to its clamped `timeout_ms` (default `ocr_timeout_sec`, at most `max_timeout_sec`), returning `503 VISION_POOL_BUSY` if no worker is leased in time. When `ocr_workers` is `0`, it returns `501 VISION_SERVICE_DISABLED`.

### 5. Geometric Session (`POST /v1/session/sync` & `POST /v1/session/results`)

Maintains a per-workbook mirror of `=PY()` cells in [`formula_mirror.py`](formula_mirror.py) and evaluates them sequentially in strict row-major order `(sheet, row, col)` on one dedicated runner thread per active session. Both routes require a non-reserved `?session_id={id}` URL query parameter and accept `application/json` only (multipart bodies return `400 BAD_REQUEST_BODY`).

Each `?session_id=` identifies one workbook session, which may or may not have synced `=PY()` cells attached. A workbook session with a cell mirror is a geometric session: its cells recalculate in row-major sheet order, and the mirror is held in memory by the replica that received the sync. A workbook that only calls `/v1/execute` has no mirror, so `/v1/session/results` answers `"unknown_session"` until a full-snapshot `/v1/session/sync` (`partial` false or omitted) creates one. The URL already names the workbook, so entries in `cells`, `ops`, and `results` identify a cell by `[sheet, row, col]` alone.

- **`POST /v1/session/sync?session_id={id}`** — applies cell-list updates (`cells`), cell ops (`set`, `delete`, simultaneous `move`), `init_script`, `run`, and `reset` without blocking on cell execution or session reset:
  ```json
  {
    "id": "corr-1",
    "partial": false,
    "cells": [[0, 0, 0], [0, 2, 0], [0, 4, 2]],
    "ops": [
      {"op": "set", "cell": [0, 0, 0], "code": "x = data * 2; x", "data": 5, "waits_on": [], "seen": 0},
      {"op": "set", "cell": [0, 2, 0], "code": "y = x + 1; y", "waits_on": [], "seen": 0}
    ],
    "init_script": null,
    "run": false,
    "reset": false
  }
  ```
  Response (`200 OK`):
  ```json
  {
    "id": "corr-1",
    "status": "ok",
    "pass_id": 1,
    "started": true,
    "missing": [[0, 4, 2]]
  }
  ```
  - `status` is `"ok"`, `"unknown_session"` (`partial: true` for an unknown or idle-expired session), or `"out_of_order"` (a `delete`/`move` that misses the mirror or targets an occupied unmoved cell). Non-`"ok"` leaves the mirror unchanged and signals the client to resend a full snapshot with `partial` false or omitted.
  - `partial` is an optional boolean, default `false`. `false` is a full snapshot (refill) that creates the mirror or replaces the live one; `true` is an incremental delta on a live session.
  - A refill on a live session replaces the mirror, clears the result buffer and resets trim tracking, and continues `seq` monotonically.
  - Exceeding `max_mirror_cells` or `max_mirror_bytes` returns `413 MIRROR_TOO_LARGE` without mutating the mirror.

- **`POST /v1/session/results?session_id={id}`** — long-polls up to `results_poll_sec` for cell results with `seq > after`, splicing each `"ok"` result's raw JSON value bytes directly via `dumps_cells_results`:
  ```json
  { "id": "corr-1", "after": 0 }
  ```
  Response (`200 OK`):
  ```json
  {
    "id": "corr-1",
    "status": "ok",
    "pass_id": 1,
    "running": true,
    "results": [
      {"seq": 1, "pass_id": 1, "cell": [0, 0, 0], "status": "ok", "result": 10},
      {"seq": 2, "pass_id": 1, "cell": [0, 2, 0], "status": "ok", "result": 11}
    ]
  }
  ```
  - Top-level `status` is `"ok"`, `"unknown_session"`, or `"out_of_order"` (`after` predates the trimmed result ring or is ahead of the session's sequence counter, e.g. after a service restart or idle eviction; on `unknown_session` or refill to a fresh session, reset `after` to `0`).
  - The result ring drops acknowledged entries (`seq <= after`), trims the oldest entries above `max(20000, 2 * max_mirror_cells)` entries (40 000 by default), and trims above `max_mirror_bytes` total result bytes (256 MiB by default).
  - A partial sync moves waiting results along with their cells and drops those of deleted cells, so `seq` values in a reply can skip numbers.
  - One reply carries up to 8 MiB of result bytes, half of coolwsd's 16 MiB `max_payload_bytes` cap, and always at least one result (a single larger result is sent alone). While more results wait, `running` is `true` even after the pass has ended, so a client that polls until `running` is `false` fetches the rest by asking again with `after` set to the last `seq` it received.
  - A cell whose result and base64 `"images"` together exceed 15 MiB gets an `"error"` result saying the result is too large to show, with no `"result"` or `"images"`, so it cannot block the results after it. The cell still ran, so its names stay in the session and the pass goes on.
  - Per-cell `status` is `"ok"` (with `"result"` and optional `"images"`), `"error"` (with `"error"`, including runtime errors and infrastructure faults such as `WORKER_CRASHED`), `"timeout"` (sandbox or host `EXECUTION_TIMEOUT`, with `"error"`), or `"skipped"` (no code arrived within `cell_wait_sec`).
  - When a mid-pass result carries a different `namespace_gen` than the pass's first executed cell (a lost worker, a `POST /v1/session/reset`, or an interleaved `/v1/execute` after either) after an earlier cell in the same pass left a live worker namespace (any worker reply, including `RESULT_TOO_LARGE`, not a host-kill error), the runner reruns the pass once from its first cell (re-arming `reset_to_init` when `reset_namespace_per_pass` is enabled) so later cells regain bindings from earlier cells without leftover names from the resetting cell. `FormulaProcessPool` assigns a monotonically increasing `namespace_gen` whenever a session row is created or the worker reports `namespace_created`; HTTP responses omit this internal field.
  - When a session is idle-evicted while its runner is still inside a pool call, any session recreated by a full snapshot for the same `session_id` waits for the evicted runner to exit before calling the pool.
  - A pass that cannot go on ends with an `"error"` result for every cell it has not answered, carrying the same error text: a failed `reset_session`, an unexpected runner error or pool call that raised (`INTERNAL_ERROR`), or a cell that no worker ran (`WORKER_POOL_BUSY`, `QUEUE_TIMEOUT`, `PAYLOAD_TOO_LARGE`, `WORKER_SPAWN_FAILED`, `WORKER_PIPE_BROKEN`, `SERVICE_SHUTDOWN`). A mirror cell waits for its worker only while half its timeout remains, and a miss ends the pass. Later cells do not run without the names an unrun cell defines, and the client sees no cell left busy. The next pass starts from the first cell again.
  - Long polls use a dedicated permit semaphore (`results_poll_permits = max(32, workers * 16)`) and dedicated listener headroom so waiting polls never starve `/v1/session/sync`, `/v1/execute`, `/v1/session/reset`, `/v1/vision`, or `/health`.

- **Post-init namespace snapshot per pass (`reset_namespace_per_pass`)**:
  - By default (`formula_mirror.reset_namespace_per_pass = True`), `reset_to_init` rides on each pass's cells until the first one the worker answers, clearing cell-defined bindings and `custom_tools` and re-seeding shallow references from `{session_id}:init` without re-running `init_script`. A host error with no worker reply, such as a timeout before the request was sent, leaves it armed for the next cell. Deleted cells therefore drop their variables on the next pass, while `init_script` runs once and `sys.modules` stays warm.
  - Because re-seeding copies shallow references, rebindings in a cell revert on the next pass, while in-place mutations to containers created by `init_script` persist until an explicit `reset: true` or `init_script` change runs `reset_session` and re-executes `init_script`.

### 6. HTTP Status Codes & Error Semantics

Each error `code` and its status live in [`error_codes.py`](error_codes.py); `tests/compute_service/test_error_codes.py` keeps this table in step.

| HTTP Status | Condition | Response Payload Shape |
| :--- | :--- | :--- |
| **`200 OK`** | Evaluation completed (success, runtime evaluation error, or a vision helper error such as VISION_ERROR or INVALID_PARAM); session reset succeeded (including unknown / already-gone); cell sync or results poll answered (`ok`, `unknown_session`, or `out_of_order`). A cell timeout (`EXECUTION_TIMEOUT`), `REQUEST_NOT_SERIALIZABLE`, `MISSING_DEPENDENCIES`, and `MISSING_CODE` take the route default; any formula error inside forwarded `result_json` stays 200 so the sheet shows the text | `{"id"?: "...", "status": "ok"\|"error", "result"\|"error": ..., "traceback"?: "..."}` |
| **`400 Bad Request`** | Malformed JSON or multipart (`BAD_REQUEST_BODY`), missing `code`, `code` or `init_script` longer than `max_code_chars` (`CODE_TOO_LARGE`; peel, multipart, and cell sync), invalid UTF-8 in a multipart source part, missing/empty reset or cell-mirror `session_id`, `session_id` in the request body, reserved `session_id` namespace (`:init` or `isolated:`; `INVALID_SESSION_ID`), a non-finite or non-scalar `id` (`NaN`, `Infinity`, `1e9999`, or a nested value such as `[1e999]`) on execute, vision, reset, or cell mirror, a bad vision multipart body, a missing vision `image` part and `file_path` (`MISSING_IMAGE_SOURCE`; a non-string or empty path that reaches the worker is `INVALID_FILE_PATH`), vision `image` part and `file_path` together (`INVALID_REQUEST`), vision `params` that is not an object, an unknown vision `helper` (`INVALID_REQUEST`; omitted or blank stays `extract_text`), vision `file_path` not under `ocr.allow_paths` (`FILE_PATH_DENIED`), a vision path that is missing, not a regular file, or unreadable (`FILE_NOT_FOUND`, `NOT_A_FILE`, `FILE_READ_ERROR`), `Transfer-Encoding: chunked`, invalid or missing `Content-Length`, truncated body, or mid-read connection error (`BAD_FRAMING`), an unknown or malformed cell op or conflicting moves (`BAD_CELL_OP`), or unsorted or duplicate cell positions (`CELLS_NOT_SORTED`) | `{"id"?: "...", "status": "error", "code"?: "...", "error": "..."}` |
| **`401 Unauthorized`** | Missing or incorrect `Authorization: Bearer {secret}` on `/v1/execute`, `/v1/session/reset`, `/v1/vision`, `/v1/session/sync`, or `/v1/session/results` (`UNAUTHORIZED`) | `{"status": "error", "code": "UNAUTHORIZED", "error": "Unauthorized"}` + `WWW-Authenticate: Bearer` |
| **`403 Forbidden`** | Cross-origin request or non-loopback Host header in keyless mode (`CROSS_ORIGIN_REFUSED`) | `{"status": "error", "code": "CROSS_ORIGIN_REFUSED", "error": "..."}` |
| **`404 Not Found`** | Unknown path | Plaintext `Not Found` |
| **`405 Method Not Allowed`** | Known path with wrong HTTP verb; HEAD on any path gets a bodiless 405 with `Allow: GET, POST` and `Connection: close` | Plaintext `Method Not Allowed` + `Allow` header |
| **`408 Request Timeout`** | Body read timeout (JSON body) (`READ_TIMEOUT`) | `{"status": "error", "code": "READ_TIMEOUT", "error": "Request read timeout"}` |
| **`413 Payload Too Large`**| Request body exceeds `max_body_bytes` (`PAYLOAD_TOO_LARGE`), the execute frame exceeds the IPC limit (`PAYLOAD_TOO_LARGE`), the result frame does (`RESULT_TOO_LARGE`), a vision `file_path` image exceeds `max_body_bytes` (`FILE_TOO_LARGE`), or a session cell mirror exceeds `max_mirror_cells` or `max_mirror_bytes` (`MIRROR_TOO_LARGE`) | `{"status": "error", "code"?: "PAYLOAD_TOO_LARGE"\|"RESULT_TOO_LARGE"\|"FILE_TOO_LARGE"\|"MIRROR_TOO_LARGE", "error": "...", "session_reset"?: true}` (`session_reset` only with `RESULT_TOO_LARGE`) |
| **`414 URI Too Long`** | Request line exceeds 65536 bytes | Stdlib HTML error page (not JSON) |
| **`501 Not Implemented`** | `/v1/vision` when this server's `ocr_workers` is 0 (`VISION_SERVICE_DISABLED`), or the OCR backend module is not in this image (`VISION_BACKEND_MISSING`; retry cannot help). A vision pool already built in-process with workers does not make this HTTP 200. | `{"id"?: "...", "status": "error", "code": "VISION_SERVICE_DISABLED"\|"VISION_BACKEND_MISSING", "error": "..."}` |
| **`503 Service Unavailable`** | `/v1/execute`, `/v1/session/reset`, `/v1/vision`, `/v1/session/sync`, or `/v1/session/results` when the request never ran and a proxy may retry (`WORKER_POOL_BUSY`, `VISION_POOL_BUSY`, `SERVICE_SHUTDOWN`, `WORKER_SPAWN_FAILED`, `WORKER_PIPE_BROKEN`, `QUEUE_TIMEOUT`, `VISION_UNAVAILABLE`). A full main permit set queues until the request deadline, except `/v1/execute`, which waits only while half of that budget remains so a cell that starts still has at least half its time. Execute and vision use the clamped `timeout_ms` (the pool default when it is omitted: `default_timeout_sec` or `ocr_timeout_sec`, at most `max_timeout_sec`). Session reset has no `timeout_ms`; its budget is `max_timeout_sec`, the longest cell it can be queued behind, spent on the permit, the session gate and the worker lease; the worker-side reset action itself has a fixed 5 s budget. 503 is that timeout. A few milliseconds of queueing is the steady state at 200–400 rps and stays HTTP 200. Sticky execute, session reset, and `/v1/session/sync` share the main permit pool, `/v1/session/results` uses its own poll permit pool, and `/v1/vision` uses its own vision permit pool (`vision_permits = ocr_workers * 2`). When all poll or vision permits are held, the next request gets an immediate 503 with `Retry-After: 1` instead of waiting on a listener. A vision request with a permit waits for its worker up to its clamped `timeout_ms`, and one that never leased a worker is `VISION_POOL_BUSY` at 503, same as the route's accept-deadline pre-check. coolwsd treats 503 (any non-200) as transient: the cell shows `#VALUE!` and the AddIn retries after its window. | `{"id"?: "...", "status": "error", "code": "...", "error": "..."}` |
| **`500 Internal Server Error`**| Unhandled server exception (`INTERNAL_ERROR`), missing `wsgi.input`, JSON encoding failure (`INTERNAL_ERROR`), worker-side session reset error, a worker that died, rejected a response frame, or returned no frame (`WORKER_CRASHED`, `WORKER_IPC_ERROR`, `EMPTY_RESPONSE`), or a dict-shaped internal fault (`VISION_WORKER_ERROR`, `WORKER_EXECUTION_ERROR`). A `WORKER_EXECUTION_ERROR` wrapped in forwarded `result_json` stays HTTP 200 | `{"id"?: "...", "status": "error", "code"?: "...", "error": "..."}` |

---

## Authentication (shared Bearer secret)

coolwsd sends `Authorization: Bearer {security.python_compute.api_key}` when that
key is non-empty. Configure the **same** secret on the service:

| Source | How |
|--------|-----|
| Environment | `PYTHON_COMPUTE_API_KEY=...` |
| Key file | `PYTHON_COMPUTE_API_KEY_FILE=/path` or `--api-key-file /path` |
| Config JSON | `"auth": { "api_key_file": "..." }`. A raw `api_key` in the file is a startup error. |

There is **no** `--api-key` CLI flag (secrets in argv are visible in `ps`).

Rules:

- **Loopback and no key** → `/v1/execute` and `/v1/session/reset` are open (local dev/test only).
- **Host header validation in keyless mode** → When running without an API key, the server rejects requests with a missing, empty, or non-loopback `Host` header with `403 Forbidden` (for example, accessing via a Docker service name such as `http://python-compute:8000` gets 403, and an HTTP/1.0 client that omits `Host` does too). Only loopback Host headers (`localhost`, `127.0.0.1`, `[::1]`) are accepted.
- **Empty bind address (`--host ""`)** → Binding `--host ""` binds loopback interfaces only.
- **Any other bind without a key** → `ComputeSettings.validate` refuses to start. This includes `0.0.0.0` and `::`. `docker-entrypoint.sh` only execs the server.
- **Key configured** → `/v1/execute`, `/v1/session/reset`, `/v1/vision`, `/v1/session/sync`, and `/v1/session/results` require a `Bearer {token}` match
  (`hmac.compare_digest` on the UTF-8 bytes). The scheme prefix `Bearer ` is matched case-insensitively per RFC 7235 (`bearer `, `BEARER `, etc.). A non-ASCII token or key is a 401 or a match, not a dropped connection. Failures return HTTP 401 + `WWW-Authenticate: Bearer`.
- `PYTHON_COMPUTE_API_KEY` is not stripped. A key file drops one trailing newline and keeps surrounding spaces. The same secret text is the same bytes from either source.
- **Unknown JSON keys** are a startup error. A raw `api_key` in the file is a startup error.

Match coolwsd (`coolwsd.xml`):

```xml
<net>
  <lok_allow>
    <host desc="The Python compute service.">127\.0\.0\.1</host>
  </lok_allow>
</net>
<security>
  <python_compute>
    <enable type="bool">true</enable>
    <url>http://127.0.0.1:8000/v1/execute</url>
    <api_key>same-secret-as-service</api_key>
    <timeout_secs type="int">60</timeout_secs>
    <max_payload_bytes type="int">16777216</max_payload_bytes>
  </python_compute>
</security>
```

A `lok_allow` entry is a regex matched against the whole host, so escape dots (`compute\.example\.com`); use CIDR when the URL host is an IP. `--o:net.lok_allow.host` replaces the first `<host>` already in the section, so add a `<host>` line instead if your file already lists hosts.

coolwsd caps the request and response payload at 16 MiB (`max_payload_bytes`). The compute service default body cap is 32 MiB (`PYTHON_COMPUTE_MAX_BODY_BYTES`) and the worker frame cap is 33 MiB (`COMPUTE_MAX_PAYLOAD_BYTES`). coolwsd checks the compute URL host against `net.lok_allow` and the allowed WOPI hosts whenever that section exists, as it does in the shipped `coolwsd.xml`; list the service host there (above).

For what Collabora sends on `/v1/execute`, see [What Collabora sends](#what-collabora-sends). Plots are returned as `images[]` whose `format` follows `images.formats` (default `png`, `jpeg`, `webp`; the first entry is the one drawn) with base64 data. An image-only result is `null`, and a mixed list keeps its values with `null` in place of each image. For how Collabora displays an image-only result, see the image row in [What Collabora sends](#what-collabora-sends). When `svg` is listed and is first, an SVG over 1 MiB is sent as PNG only if `png` is also listed; `svg` alone stays SVG. Which figures are sent: see `docs/scripting/numpy-domains.md` ('Which figures become pictures'). The compute image does not insert picture shapes into the document.

---

## Configuration & Ops (no writeragent.json)

Precedence (later wins): defaults → `--config` / `PYTHON_COMPUTE_CONFIG` JSON →
`PYTHON_COMPUTE_*` env → `--host` / `--port` / `--api-key-file`. An empty value is ignored and falls back to JSON or the default, with a warning.

Example JSON: [`python-compute.example.json`](python-compute.example.json). The file takes only the nested `listen`, `auth`, `limits`, `ocr`, `images`, and `logging` sections; a flat top-level key such as `port` is an unknown-key error. The `engine.compiled` key and the `PYTHON_COMPUTE_COMPILED` variable are gone: the variable is ignored, but a config file that still has an `engine` section must drop it, or the service refuses to start.

| Variable | Meaning | Default |
|----------|---------|---------|
| `PYTHON_COMPUTE_HOST` | Bind address (loopback default) | `127.0.0.1` |
| `PYTHON_COMPUTE_PORT` | Listening port | `8000` |
| `PYTHON_COMPUTE_API_KEY` | Shared Bearer secret (not stripped) | `""` |
| `PYTHON_COMPUTE_API_KEY_FILE` | Path to secret file (strip one trailing newline) | `""` |
| `PYTHON_COMPUTE_CONFIG` | Path to JSON config | `""` |
| `PYTHON_COMPUTE_LOG_LEVEL` | Log verbosity (`DEBUG`, `INFO`, `WARN`, `ERROR`) | `INFO` |
| `PYTHON_COMPUTE_MAX_BODY_BYTES` | Request body and vision `file_path` cap | `33554432` (32 MiB) |
| `PYTHON_COMPUTE_DEFAULT_TIMEOUT_SEC` | Default execution timeout in seconds | `30` |
| `PYTHON_COMPUTE_MAX_TIMEOUT_SEC` | Upper bound clamp for `timeout_ms` | `600` |
| `PYTHON_COMPUTE_WORKERS` | Number of formula worker subprocesses. | `2` |
| `PYTHON_COMPUTE_WORKER_MAX_TASKS` | Tasks before recycling formula worker | `10000` |
| `PYTHON_COMPUTE_IDLE_WORKER_TTL_SEC` | Worker process idle timeout in seconds before termination. Finite and >= 0; Infinity, NaN, and `1e9999` are rejected. `0` disables eviction (the reaper does not start). | `3600` (1 hour) |
| `PYTHON_COMPUTE_OCR_WORKERS` | Dedicated OCR/Vision worker subprocesses | `0` (disabled by default) |
| `PYTHON_COMPUTE_OCR_TIMEOUT_SEC` | OCR/Vision execution timeout in seconds | `60` |
| `PYTHON_COMPUTE_OCR_MAX_TASKS` | Tasks before recycling OCR worker process | `100` |
| `PYTHON_COMPUTE_MAX_CODE_CHARS` | Max `code` string length | `262144` |
| `PYTHON_COMPUTE_MAX_MIRROR_CELLS` | Max mirrored `=PY()` cells per session (`413 MIRROR_TOO_LARGE` above) | `20000` |
| `PYTHON_COMPUTE_MAX_MIRROR_BYTES` | Max stored code and data bytes per session mirror (`413 MIRROR_TOO_LARGE` above); the result ring has its own byte limit of the same size | `268435456` (256 MiB) |
| `PYTHON_COMPUTE_CELL_WAIT_SEC` | Max seconds a mirror pass waits for missing cell code or fresh `waits_on` data | `5.0` |
| `PYTHON_COMPUTE_RESULTS_POLL_SEC` | Max seconds `/v1/session/results` long-polls before returning an empty batch | `25.0` |
| `PYTHON_COMPUTE_MIRROR_IDLE_SEC` | Idle seconds without an active poll or sync before a session mirror is evicted | `3600.0` (1 hour) |
| `PYTHON_COMPUTE_OCR_ALLOW_PATHS` | `{os.pathsep}`-separated prefixes allowed for vision `file_path` (empty = deny) | `""` |
| `PYTHON_COMPUTE_IMAGE_FORMATS` | Comma-separated matplotlib formats for a plot. The first entry is rendered; an `svg` first entry can come back as `png` (see the `images[]` paragraph above). Allowed: `png`, `jpeg`, `webp`, `svg`. Collabora's add-in accepts `png` and `jpeg` and refuses `webp` and `svg`, so put `webp` or `svg` first only for another client. | `png,jpeg,webp` |

Key file permissions: readable only by the service user (e.g. mode `0400`). `./compute_service/start-docker.sh` runs the container as the invoking uid and gid, so a mode `600` file owned by that user is readable. The image user's uid does not have to match the host file.

### Production / Collabora Online

coolwsd is the only hop that should reach this process. Bind loopback, set the same Bearer secret as `security.python_compute.api_key`, and do **not** mount a host venv or docker.sock. The script engine (`plugin/contrib/compiled_python_executor`) is not a hard sandbox boundary (`sandbox.py`: C extensions in pandas, numpy, PIL, and matplotlib can perform file I/O). Run the container only on loopback or a private network reachable only by coolwsd. Always set the API key: the container binds `0.0.0.0` and refuses to start without an API key configured.

The AST sandbox allowlist is wider than the wheels installed in the container image: `import pint`, `import PIL`, `import statsmodels`, `import seaborn`, `import networkx` and `import openpyxl` work. The viz, symbolic, units, and quant facades and their venv modules ship in the bundle (`trusted_dispatch` and `sheet_layout` ship with them); `calc` (the `calc_functions` facade) and `duckdb_sql` stay out. `import duckdb` is allowlisted in the sandbox but duckdb is not installed in the image (`session_duckdb` is absent with `duckdb_sql.py` excluded).

`file_path` on `/v1/vision` is **denied** unless `ocr.allow_paths` is set. The worker resolves the path and checks the same prefixes again before `open`, so a symlink inside an allowed directory cannot point outside. Send the raw `image` part. On this container image, OCR workers default to 0, and requests to `/v1/vision` return HTTP 501 `VISION_SERVICE_DISABLED`. When OCR workers are enabled but a backend module is missing from the image, the same route returns HTTP 501 `VISION_BACKEND_MISSING`.

`--network=none` cannot be combined with `-p` (published ports need a network namespace). Publish to loopback on the host, or use an internal bridge **without a default route**. Tenant sockets still fail via the AST sandbox plus missing egress.

`load_settings` refuses a non-loopback bind that has no API key, so `python compute_service/server.py --host 0.0.0.0` fails the same way as the image. `./compute_service/start-docker.sh` still requires `PYTHON_COMPUTE_API_KEY` or `PYTHON_COMPUTE_API_KEY_FILE` before it publishes a port. A relative key-file path is resolved from the directory where you run the script (before the script `cd`s to the repo root) and mounted read-only at `/run/secrets/python_compute_api_key`. The container's `PYTHON_COMPUTE_API_KEY_FILE` is that mount. When `PYTHON_COMPUTE_API_KEY` is set, the script writes it to a mode-600 temp file and mounts that instead. It does not pass `-e PYTHON_COMPUTE_API_KEY` (that value shows up in `ps`). If both are set, the env key wins, same as `load_settings`. `PYTHON_COMPUTE_PORT` (default `8000`) is the published host port and the port inside the container (`127.0.0.1:$PORT:$PORT`). The script also passes `--init` and `--user` of the invoking uid and gid. Loopback with no key remains allowed for a process you start yourself; the script will not publish a port without a key.

```bash
PYTHON_COMPUTE_API_KEY=same-secret-as-coolwsd ./compute_service/start-docker.sh
# or a key file, from the directory where you run the script:
PYTHON_COMPUTE_API_KEY_FILE=./secret ./compute_service/start-docker.sh
# or another port:
PYTHON_COMPUTE_PORT=9001 PYTHON_COMPUTE_API_KEY_FILE=./secret ./compute_service/start-docker.sh
```

Stateful execution **must** use a per-document `session_id` query parameter (`?session_id={id}`) (not a user id); without it, cells are one-shot isolated. coolwsd should `POST /v1/session/reset?session_id={id}` on Reset Python Session and document close; merged Collabora does neither and sends no `session_id` ([status](#what-collabora-sends)). Idle worker TTL (`idle_worker_ttl_sec`) is the safety net if reset is missed: once the worker sits idle past that timeout, the process is terminated and its sessions die with it.

#### Docker Compose with coolwsd

The `coolwsd` image must be built with `--enable-python-compute`; no released Collabora Online image includes it yet.

Generate a shared Bearer secret, write `.env`, and start both services:

```bash
openssl rand -hex 32 > python_compute_api_key && chmod 600 python_compute_api_key
printf 'COOL_IMAGE=%s\nPY_COMPUTE_KEY=%s\nCOMPUTE_UID=%s\nCOMPUTE_GID=%s\n' your/coolwsd:tag "$(cat python_compute_api_key)" "$(id -u)" "$(id -g)" > .env && chmod 600 .env
docker compose up -d
```

The compute service strips one trailing newline from the key file, so the file and `.env` hold the same key.

```yaml
services:
  collabora:
    image: ${COOL_IMAGE}            # coolwsd built with --enable-python-compute
    ports: ["9980:9980"]
    environment:
      aliasgroup1: https://wopi.example.com:443   # your WOPI host and usual settings
      extra_params: >-
        --o:security.python_compute.enable=true
        --o:security.python_compute.url=http://python-compute:8000/v1/execute
        --o:security.python_compute.api_key=${PY_COMPUTE_KEY}
        --o:net.lok_allow.host=python-compute
    networks: [web, compute]
    depends_on:
      python-compute: {condition: service_healthy}
    restart: unless-stopped
  python-compute:
    image: ghcr.io/keithcu/writeragent-compute:latest
    user: "${COMPUTE_UID}:${COMPUTE_GID}"
    init: true
    read_only: true
    tmpfs: ["/tmp:rw,size=64m,mode=1777"]
    mem_limit: 1g
    memswap_limit: 1g
    cpus: 1
    pids_limit: 256
    security_opt: ["no-new-privileges:true"]
    cap_drop: [ALL]
    environment:
      PYTHON_COMPUTE_API_KEY_FILE: /run/secrets/python_compute_api_key
    secrets: [python_compute_api_key]
    networks: [compute]
    restart: unless-stopped
secrets:
  python_compute_api_key: {file: ./python_compute_api_key}
networks:
  web:
  compute: {internal: true}
```

- `user:` lets the container read a mode-600 key file, as `start-docker.sh` does with `--user`.
- `internal: true` gives `python-compute` no route out.
- `extra_params` puts the key in `coolwsd`'s argv; for production, set it in a mounted `coolwsd.xml`.

#### Smoke check

- `docker compose ps` shows `python-compute` as `healthy`.
- Before wiring `coolwsd`, you can verify the image directly with `compute_service/smoke-docker.sh ghcr.io/keithcu/writeragent-compute:latest`.
- In a spreadsheet, `=PY("1+1")` shows `#BUSY!` and then `2`.

| Cell / coolwsd log | Fix |
|---|---|
| `#DISABLED` | `enable` is false, or the build lacks `--enable-python-compute` |
| `#VALUE!` + log `Rejected python compute request to host not in KIT allowlist` | Add the `lok_allow` host |
| `#VALUE!` + log `Python compute: HTTP 401` (log level `information` or higher) | The `api_key` differs from the service key |
| `#VALUE!` + `Network error reaching Python compute service` | Check `url`, or verify `python-compute` is up |

#### Writing `=PY()` in Online: code in a cell

In a formula string literal, every `"` inside the Python code must be doubled (`=PY("x = ""a""")`), and the formula bar shows it doubled.

Instead, put the Python code in a text cell and pass that cell reference as the first argument: `=PY(A1; B1:B10)`. Calc sends `A1`'s text unchanged as `code`, and editing `A1` recalculates the formula. Use **Ctrl+Enter** to insert a new line inside the cell.

For example, put `import numpy as np` on line 1 and `np.mean(data)` on line 2 of `A1`, then enter `=PY(A1; B1:B4)` in `C1`.

Caveats:
- In an `.xlsx` document Calc drops line breaks from a referenced cell, so keep multi-line code in ODS or write it on one line with `;`.
- Start the cell with `'` or format it as Text when Calc would otherwise parse the code as a number or date (such as `1/2`).
- Single-cell `=PY()` shows only the top-left value of a grid until dynamic array spill lands; enter the formula as an array formula to display the full grid.

---

## Lifecycle & Signal Handling

- **Graceful Shutdown**: The service traps `SIGTERM` and `SIGINT`.
- When `SIGTERM` is received (from Kubernetes pod termination or `docker stop`), a background thread asks the accept loop to stop. `serve_forever` returns immediately via a wake self-pipe, and the listening sockets close in that `finally`. The process waits up to 30s for handlers that have already started. Connections still in the accept queue when that wait ends are cancelled and their sockets are closed. A handler that already started is not cancelled. Pool threads and the `http-drain` waiter are daemons; they do not keep the process alive (`test_sigterm_abandons_inflight_execute_and_exits` exits while its 8s cell is still running). A cell still running at the end of the wait is abandoned. The server terminates worker subprocesses and cleans up resources.
- **Second signal**: A second `SIGTERM` or `SIGINT` calls `os._exit(1)`, which skips the drain and pool shutdown above. On Linux each worker sets `PR_SET_PDEATHSIG` (`SIGKILL`), so it dies with the server. Other platforms have no equivalent, and workers can be left orphaned.

---

## Two-Tier Isolated Process Pool Architecture

The Python Compute Service is structured as a resilient master HTTP server fronting two specialized subprocess worker pools:

### 1. Master HTTP Router (~20MB RAM)
- Ultra-thin network process that accepts HTTP connections, verifies Bearer authentication tokens, and forwards each job as a **length-prefixed Pickle 5 envelope** on the worker's stdin pipe. Large formula `data` / results are **raw JSON bytes** inside that envelope (not a second codec stage).
- **HTTP listener**: The base accept pool is $\max(8, W + O + 4)$ threads, where $W$ is formula workers and $O$ is OCR workers (8 by default), plus `results_poll_permits = max(32, W * 16)` dedicated listener slots for `/v1/session/results` long-polls and `vision_permits = O * 2` dedicated listener slots for `/v1/vision` (threads are created lazily on demand). Execute (isolated or sticky), session reset, and `/v1/session/sync` share one semaphore of $\max(8, W + O + 4) - 2$; `GET /health` has a thread of its own, so it answers while all listeners wait. `/v1/session/results` uses its own `results_poll_permits` semaphore and `/v1/vision` uses its own `vision_permits` semaphore so waiting polls or OCR requests never starve syncs or executes; excess polls and vision requests get an immediate 503 with `Retry-After` instead of waiting on a listener thread (a vision request that acquires a permit waits for its worker up to its clamped `timeout_ms`). Other routes wait on a permit until the request deadline instead of failing immediately, except `/v1/execute`, which waits only while half of that budget remains, and permits go to waiters in arrival order. Past that wait the worker pool lease (`lease_specific` / `lease_any`) queues for a worker under the same clock; execute also stops leasing once less than half the budget is left, and answers `QUEUE_TIMEOUT` or `WORKER_POOL_BUSY` without running the cell. `lease_any` also serves waiters in arrival order. A header or body read occupies its listener before the permit. Because connections are parked before dispatch, further requests wait for a listener without a cap; that wait counts toward the request deadline, and the body-read limit starts when a listener takes the request.
- **HTTP/1.1 & Transfer Semantics**: The server speaks HTTP/1.1 and parks idle keep-alive connections for the next request. An HTTP/1.0 request is answered with `Connection: close` (keep-alive is not advertised for 1.0). A chunked body is not decoded; body-reading routes return `400 Bad Request` and close. A 401 or a reset permit failure before that read also closes when `Transfer-Encoding` contains `chunked`, including together with `Content-Length`. The reset body is read before the permit. `/v1/execute` and `/v1/vision` also return 400 when `Content-Length` is missing. `/v1/session/reset` treats a missing or zero `Content-Length` as an empty body. A total body-read deadline keeps a slow client from holding a listener thread. Request line and headers use a 10 s per-read socket timeout; a stall past it closes the connection with no response. A malformed request line gets `400` with an HTML body, and the connection closes. A pipelined request already in the buffer is served by the same worker; an idle connection holds no thread, closes after 30 s, and the oldest closes when more than 500 are parked.
- **Sticky sessions**: A sticky call queues for its designated worker inside the pool while holding a shared permit. A burst of sticky calls for one busy worker can take every permit while other workers idle, and isolated calls then wait or return 503. Size listeners for the largest such burst: the permits are $\max(8, W + O + 4) - 2$, so add formula or OCR workers to raise it.
- **Unbreakable Design**: The master process never executes user code directly, ensuring that user errors, native crashes, or memory spikes cannot destabilize the HTTP service.

### Internal wire: JSON-forward

LibrePy desktop `=PY()` is a **different product** (Pickle5 + `split_grid`, no HTTP hop). Do not regress that path when changing compute. Desktop detail: [`docs/scripting/numpy-serialization.md`](../docs/scripting/numpy-serialization.md).

Kit HTTP is MIME-dispatched — [peel vs multipart](#http-ingress-peel-vs-multipart). Both are live. Which one Collabora uses: [What Collabora sends](#what-collabora-sends). Peel goes away once Collabora sends multipart. Multipart is the preferred wire (control JSON, raw source parts, raw grid; boundary scan, no email parser). Egress does not care which ingress you used.

The host is a proxy: auth, sticky routing, timeouts, worker lease. One deserialize of `data` happens on the **worker**. Small control fields may be deserialized on the host. The expensive rule is **no host re-serialize** of large ingress or egress.

**Compute JSON-forward** ([`json_forward.py`](json_forward.py)):

- Peel (transitional): scan the top-level JSON object; `json.loads` only isolated small values. The `data` value is sliced from the request body unchanged. A kit `data_json` string field is also accepted (inner text becomes the forwarded blob). Retire this walker once Collabora no longer sends peel.
- Multipart (preferred): `parse_multipart_execute` boundary-scans the body and `json.loads` only the small `meta` part (`id`, `mode?`, `timeout_ms?`; 64 KiB cap). `code` and `init_script` are raw UTF-8 parts. Peel passes those fields as strings. Both are character-capped with `max_code_chars` (not byte length). Shared vs isolated is derived from the URL `session_id` query, not client `mode`. `data` is `data_json` as-is. `meta` must not nest `code`, `data`, `data_json`, or `init_script`.
- Envelope: `{id, code, session_id (sticky calls only), init_script, timeout_sec, expect_namespace?, data_json: bytes}`. Pickle copies the byte buffer; it does not walk the JSON tree and there is no `split_grid` field on this pipe.
- Worker: `json.loads(data_json)` → sandbox → [`json_egress.normalize_execute_response`](json_egress.py) → `dumps_response` (`json.dumps(..., allow_nan=False)`, lone surrogates become U+FFFD) → `{status, result_json}`. Plots `find_image_payloads` returns move to `images` and become null in `result`. An image that scan did not return stays inline; it is not replaced with null.
- HTTP: `_start_raw_json` writes `result_json` as the response body.

**Pickle framing** (control envelope only — [`plugin/framework/ipc.py`](../plugin/framework/ipc.py) `AllowlistUnpickler`, [`worker_stdio.py`](worker_stdio.py)):

- Write: `pickle.dumps(dict, protocol=5)` prefixed with a 4-byte big-endian length.
- Read: 4-byte size, then exactly *N* bytes, `pickle.loads`.
- Spawn handshake: the child writes `{status: "ready", pid: ...}` before the request loop.
- Formula workers allow up to ~33 MiB per frame so a 32 MiB HTTP body can travel as `data_json`.

Vision workers share the pickle framing. Vision uses the same multipart boundary scan as execute. The host `json.loads` only the `meta` part; the raw `image` part is forwarded as `image_bytes` on the pickle frame, with no Base64 step.

Kit-side dumb JSON contract: [`docs/scripting/numpy-jailsafe.md`](../docs/scripting/numpy-jailsafe.md).

### 2. Tier 1: Formula Compute Pool (`FormulaProcessPool`)
- **Single-Threaded Child Subprocesses**: Each worker is a dedicated, single-threaded OS process running a synchronous IPC loop with exclusive lease occupancy (0 worker threads inside the child), ensuring determinism and zero race conditions.
- **Linear Algebra / BLAS Thread Limits**: Numerical and vector libraries (`OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS`, `MKL_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`, `NUMEXPR_NUM_THREADS`) default to `1` thread per worker process via `setdefault()`. In multi-worker server pools, allowing each child process to spawn thread pools sized to all host CPU cores causes severe CPU over-subscription and cache thrashing on rapid calculations. Restricting each worker process to 1 thread ensures clean multi-core scaling across pool processes. (Note: LibrePy desktop is unconstrained and uses full system/user multithreading for desktop Calc workbooks).
- **GIL Elimination**: Each worker runs its own Python interpreter, achieving true parallel multi-core scaling for pure-Python and NumPy workloads.
- **Sticky Session Affinity**: For stateful calculations (calls with a `session_id`), requests with the same `session_id` are routed to the process that owns that workbook. The supervisor maps are a cache of that pid: when the process exits, every session on it is dropped, and a respawn is not the same workbook. Clean workers without shared sessions are preferred for isolated work (calls without a `session_id`); however, when all idle workers hold shared sessions, isolated work falls back to the worker with the fewest sessions to avoid starving isolated calculations while waiting for shared session TTL. Shared sessions on one process still occupy it exclusively (one cell at a time). There are no explicit per-host caps on the number of active shared sessions: only coolwsd calls this service, and container OOM kills everything if memory limits are exceeded.
- **Stderr log**: Each worker's stderr is a file, read when a spawn fails or a request fails and kills the child, and removed when the child is reaped. The host keeps the last 64 KiB after each request, on each idle-reaper scan, and when a reap leaves the child alive, so one chatty child cannot grow the file between requests. A pipe would need a drain thread so a noisy child cannot fill the kernel buffer and deadlock the handshake. After `wait` reaps the child, the parent closes its stdin and stdout copies instead of leaving them until the `Popen` object is collected.
- **Timeouts**: The accept timestamp, the worker lease, and the child share one deadline. A cell must start while at least half of that budget remains; otherwise the pool returns `QUEUE_TIMEOUT` or `WORKER_POOL_BUSY` and the cell never runs. Reaping the previous child is inside that deadline; if the reap leaves under one second on a longer request, the slot does not start a new process. A one-second budget stays usable with a short remainder so the pool can lift it to one second. A dead slot does not `Popen` once less than 0.25s is left on that clock. The child is given the time still left and returns an error frame when its alarm fires, so a normal timeout leaves the process up. `SIGKILL` is only when that frame never arrives. The exit callback runs only after `wait` reaps the pid, and that kill drops every shared session on it. A child still alive after the reap wait keeps the slot and its sessions.
- **Task Recycling**: After `worker_max_tasks` (default: 10000) the slot is killed and left dead; the next lease respawns it. Workers holding active stateful sessions (calls with a `session_id`) skip that kill so the workbook stays up. Every consumed response counts toward `worker_max_tasks`, including a cell that raised; a response sent after an abandoned timeout retires the worker on release.
- **Idle Worker Reaper**: All worker pools terminate worker subprocesses that remain idle for > `idle_worker_ttl_sec` (default: 1 hour) to free system RAM. A dead pid is not idle. The next lease claims that slot and the following request respawns it after a ready handshake. A worker idle past `idle_worker_ttl_sec` is killed and every shared session on it is lost; the next sticky call that observes that loss reports `session_reset` once.

### 3. Tier 2: Isolated Vision & OCR Pool (`VisionProcessPool`)
- Dedicated worker subprocesses (`ocr_workers`, default `0`, disabled until configured) for heavy Docling and PaddleOCR tasks.
- Confines heavy Machine Learning models, C++ image decoders, and image buffers to a disposable child process so formula calculations are never blocked.

### 4. Performance Benchmarks: Why Process Pools?

To evaluate the trade-off between **In-Process Threaded Execution** and **Subprocess Pickle IPC**, we benchmarked real-world calculation latencies across 100 iterations per scenario using `scripts/benchmark_ipc_vs_inprocess.py`:

```text
================================================================================
Execution Architecture Benchmark: In-Process vs Subprocess Pickle IPC
================================================================================

1. Micro Calculation (result = 1 + 2):
  In-Process:            Mean =   0.31 ms | p50 =   0.29 ms
  Subprocess Pickle IPC: Mean =   0.47 ms | p50 =   0.42 ms
  Overhead vs In-Process: +0.16 ms (+160 microseconds)

2. NumPy Vector Math (1,000 floats):
  In-Process:            Mean =   1.35 ms | p50 =   1.19 ms
  Subprocess Pickle IPC: Mean =   3.33 ms | p50 =   3.21 ms

3. Tabular 2D Grid (100x10 matrix column means):
  In-Process:            Mean =   2.48 ms | p50 =   2.19 ms
  Subprocess Pickle IPC: Mean =   4.08 ms | p50 =   4.04 ms
================================================================================
```

#### Architectural Rationale & Benefits
1. **Negligible IPC Overhead**:
   - The IPC roundtrip over local binary pipes adds only **sub-millisecond latency**. Compared to standard browser-to-server HTTP network latency (typically 10–50 ms), this overhead is imperceptible (<1% of network roundtrip).
2. **Hard `SIGKILL` on Infinite Loops**:
   - In-process threads cannot be forcefully killed without destabilizing or terminating the entire Python interpreter. A formula timeout returns an error frame and leaves the process up. `SIGKILL` is reserved for a child that never writes that frame, and it drops every shared session on that pid.
3. **Total Fault & Crash Isolation**:
   - If user code or a third-party C/C++ extension triggers a segmentation fault (`SIGSEGV`) or abort, only that disposable child worker crashes. The master HTTP server and all other active sessions remain 100% unaffected and a replacement worker is automatically spawned.
4. **Complete GIL Bypass**:
   - Each worker runs in its own OS process with a dedicated Python interpreter, providing true linear multi-core scaling across all CPU cores for pure-Python loops.
5. **Periodic Memory Recycling**:
   - After `worker_max_tasks` (default: 10000) the slot is killed and the next lease respawns it, so a long-running process does not keep a fragmented heap. Active stateful sessions defer that kill until session reset.

---

## Logging & Observability

The service uses standard Python `logging` under the logger name `compute_service`.
Log format includes timestamps, log level, request IDs, modes, code size, execution durations, and status:

```text
2026-08-17 20:00:00,123 [INFO] compute_service: Starting Python Compute Service on 127.0.0.1:8000 (auth=yes, workers=2, ocr_workers=0)...
2026-08-17 20:00:01,456 [INFO] compute_service: exec /v1/execute id='req-123' mode=isolated session=None code_len=32 timeout=30s
2026-08-17 20:00:01,489 [INFO] compute_service: done /v1/execute id='req-123' status='ok' duration=32.40ms
```

---

## Docker & Container Hardening

`make build-compute` writes the runtime bundle to `build/bundle-compute/`.
`docker build -f compute_service/Dockerfile -t python-compute .` from the repository root runs the bundle builder in a multi-stage Docker build and copies the result into a slim final image.

```bash
docker build -f compute_service/Dockerfile -t python-compute .
docker run --rm --init -p 127.0.0.1:8000:8000 \
  --read-only --tmpfs /tmp:rw,size=64m,mode=1777 \
  --memory=1g --memory-swap=1g --cpus=1 --pids-limit=256 \
  --security-opt no-new-privileges \
  --cap-drop ALL \
  --user "$(id -u):$(id -g)" \
  -e PYTHON_COMPUTE_API_KEY_FILE=/run/secrets/key \
  -v /secure/key:/run/secrets/key:ro \
  python-compute
```

- See `./compute_service/start-docker.sh` for an automated launch script with these hardening flags. The image sets `PYTHON_COMPUTE_HOST=0.0.0.0` so published ports reach the process. The host publish stays on `127.0.0.1`. `start-docker.sh` publishes `127.0.0.1:$PYTHON_COMPUTE_PORT:$PYTHON_COMPUTE_PORT` (default `8000`). The default memory limit is `1g` (`PYTHON_COMPUTE_MEMORY` overrides it). `--memory-swap` equals `--memory` so there is no extra swap. The 1g limit accommodates the worker's import of numpy, pandas, sympy, and scipy.stats upon the first calculation cell (512m only covers the initial find_spec checks; matplotlib is imported only if the cell names `plt`).
- `start-docker.sh` resolves `PYTHON_COMPUTE_API_KEY_FILE` to an absolute path from the caller's working directory. It runs `--init` and `--user` as the invoking uid and gid, so a mode `600` key file owned by that user is readable on rootful Docker. An env key is mounted from a temp file. It is not placed on the `docker run` command line. Rootless Docker remaps uids: container uid 0 is the host user, so `--user $(id -u)` can make that mode `600` file look like someone else's. The startup error then includes the process uid and the file owner. SELinux hosts need `:z` or `:Z` on the `-v` mount. The script leaves the mount `:ro`.
- The image `HEALTHCHECK` calls `GET /health` with the Python stdlib. The base image has no curl. `HOME=/tmp` and `MPLCONFIGDIR=/tmp/mpl` sit on the `/tmp` tmpfs, because `--read-only` and a foreign `--user` have no writable home. Matplotlib creates `/tmp/mpl` itself.
- The `wheels` stage installs the pinned scientific stack with `pip --only-binary=:all:` into `/app/pkgs` without a compiler. The `bundle` stage runs `scripts/build_compute_bundle.py` to extract only the compute runtime closure from LibrePy and strip production code. The final stage copies `/app/pkgs` and `/out/`. Both `plugin/vision/__init__.py` and `plugin/doc/__init__.py` ship (desktop `common_module.py` does not). The viz, symbolic, units, and quant facades and venv modules ship; `trusted_dispatch` and `sheet_layout` ship with them; `calc_functions` and `duckdb_sql` stay out. OCR workers default to 0 (`/v1/vision` returns 501 `VISION_SERVICE_DISABLED`); a missing OCR backend when workers are on returns 501 `VISION_BACKEND_MISSING`.
- Formula workers drop `PYTHONPATH` before spawn, and `worker_stdio.run_compute_worker` (via `install_image_pkgs`) adds `/app/pkgs` to `sys.path` when it is present. Without that, the process reaches the ready handshake and then exits because numpy and sympy are not visible to the worker.

---

## CLI

```bash
python compute_service/server.py --help
python compute_service/server.py --config compute_service/python-compute.example.json \
  --api-key-file /run/secrets/python_compute_api_key
```

## Tests & Benchmarks

### 1. Functional Tests
```bash
pytest tests/compute_service/
# JSON-forward peel / multipart / no host re-dumps:
pytest tests/compute_service/test_json_forward.py
```

### 2. Concurrency & Throughput Benchmarks
Run the built-in benchmark harness to evaluate throughput (RPS), latency percentiles, and multi-core scaling under simulated concurrent office loads:

```bash
# Quick formula worker scaling run (evaluates 1, 2, and 4 formula workers with 4 concurrent clients)
python scripts/benchmark_compute_service.py --quick

# Worker scaling across specific worker counts and concurrency
python scripts/benchmark_compute_service.py --workers 1,2,4 --concurrency 4

# Multi-concurrency client load benchmark (1 to 32 concurrent clients)
python scripts/benchmark_compute_service.py --concurrency 1,2,4,8,16,32 --requests 50 --threads 32

# Battle-hardened stress scenario (32 clients hammering 2 workers, dual-wire peel+multipart, rapid process recycling every 25 tasks, concurrent reset traffic, gated deadline-wait + queue absorption verification, and chaos hangs+crashes recovery by default)
python scripts/benchmark_compute_service.py --stress

# Optional overrides (e.g. custom workers, disable chaos, or adjust concurrency)
python scripts/benchmark_compute_service.py --stress --workers 1 --concurrency 16
python scripts/benchmark_compute_service.py --stress --chaos none
```

#### Benchmark Archetypes & Scaling Characteristics
- **`numpy_vector` (GIL Released)**: High throughput (280+ RPS), low median latency (~7–14ms) across 1–32 client threads as NumPy frees the GIL to all CPU cores.
- **`tabular_stats` (Mixed C/Python)**: Steady 180–195 RPS for 2D spreadsheet table filtering, summary statistics, and column aggregations.
- **`stateful_session` (`mode="shared"`)**: Fast in-memory stateful recalculations (400–430 RPS) with median latency under 10ms for multi-tenant sessions.
- **`pure_python` (GIL Held)**: Constant single-interpreter CPU throughput (~30 RPS) per worker process, scaling linearly across CPU cores as formula worker subprocesses are added (`--workers 1,2,4`).

See also [`docs/scripting/numpy-jailsafe.md`](../docs/scripting/numpy-jailsafe.md) (kit JSON contract). LibrePy desktop Pickle5 + `split_grid` is not this service: [`docs/scripting/numpy-serialization.md`](../docs/scripting/numpy-serialization.md).
