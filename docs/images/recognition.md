# Image Recognition — Design (Local OCR & Detection)

**Status:** **Phase 1 + Phase 1b (Calc) + Phase 2 + Phase 3 + Phase 6 partial (LLM `extract_structure`) shipped** — Run Python Script **Vision Helpers** (`[Vision] extract_text`, `[Vision] extract_structure`) on **Writer, Calc, Draw, and Impress** (Draw/Impress return text only; no document insert). Chat **`domain=vision`** + **`image_extract_structure`** when Settings → Python venv has Docling/Paddle + css-inline (gated — hidden when stack missing). Draw/Impress text-box egress → **Phase 1b.2** (deferred). Full **`analyze_image`** multi-helper / multimodal chat image parts → later.

WriterAgent documents (Writer, Calc, Draw/Impress) embed raster images: scans, screenshots, chart photos, slide exports, logos. **LibreOffice handles graphics I/O** (export, insert, replace, dimensions). **Recognition** (OCR, layout, object detection) runs in the user's venv via the same trusted-module pattern as [`analysis.py`](../../plugin/scripting/analysis.py) and [`embeddings_index.py`](../../plugin/embeddings/venv/embeddings_index.py).

**Priority:** Ship **direct user access** first (Settings + **Run Python Script → Vision Helpers**). Wire the same helpers to the chat agent (`analyze_image`) only after the manual path works.

**Phase 1 scope (Writer):** insert OCR **`html`** at the text cursor via [`insert_content_at_position`](../../plugin/writer/html_insert.py) (StarWriter HTML filter). **Phase 1b (Calc):** same HTML via [`insert_cell_html_rich`](../../plugin/calc/rich_html.py) into the cell below the graphic anchor ([`plugin/calc/vision_egress.py`](../../plugin/calc/vision_egress.py)). Draw/Impress → **Phase 1b.2**.

**Related:** [Scientific Python / venv bridge](../enabling_numpy_in_libreoffice.md) · [NumPy domain helpers](../scripting/numpy-domains.md) · [Analysis helpers UX (template)](../calc/analysis-tools.md) · [Analysis sub-agent (dev-plan style)](../calc/analysis-sub-agent.md) · [Image generation (remote)](generation.md) · [LO-DOM for vector Draw content](../writer/lo-dom-semantic-tree.md) · [Embeddings index (text, not vision)](../embeddings.md)

---

## Table of contents

1. [Executive summary](#1-executive-summary)
2. [User exposition (primary)](#2-user-exposition-primary)
3. [Current code state (grounded)](#3-current-code-state-grounded)
4. [Phase 1 development plan (agent handoff)](#4-phase-1-development-plan-agent-handoff)
4b. [Phase 1b Calc development plan (shipped)](#4b-phase-1b-calc-development-plan-shipped)
4c. [Phase 3 development plan (shipped)](#4c-phase-3-development-plan-shipped)
5. [Use cases](#5-use-cases)
6. [Host vs venv split](#6-host-vs-venv-split)
7. [Supported libraries](#7-supported-libraries)
8. [Architecture](#8-architecture)
9. [Trusted helpers (planned API)](#9-trusted-helpers-planned-api)
10. [`extract_text` result JSON (normative)](#10-extract_text-result-json-normative)
10b. [`extract_structure` result JSON (normative)](#10b-extract_structure-result-json-normative)
11. [Selection and error UX](#11-selection-and-error-ux)
12. [IPC and worker payload](#12-ipc-and-worker-payload)
13. [Install, models, and self-check](#13-install-models-and-self-check)
14. [Caching](#14-caching)
15. [Security and sandbox](#15-security-and-sandbox)
16. [Implementation phases](#16-implementation-phases)
17. [Phase 1 acceptance criteria](#17-phase-1-acceptance-criteria)
18. [LLM access (deferred)](#18-llm-access-deferred)
19. [Out of scope](#19-out-of-scope)
20. [Suggested agent prompt](#20-suggested-agent-prompt)
21. [Visual/layout HTML fidelity (partly shipped)](#21-visuallayout-html-fidelity-partly-shipped)

---

## 1. Executive summary

| Layer | Responsibility |
|-------|----------------|
| **LibreOffice host (UNO)** | Export embedded graphics to bytes; read anchor/dimensions; insert/replace; apply OCR results to the document |
| **User venv** | **Recognition only** — OCR, document layout, tables-in-images, object/region detection |
| **User UI (first)** | **Settings → Python** + **Run Python Script → Vision Helpers** — same spirit as Calc **Analysis Helpers** |
| **Chat / LLM (later)** | `analyze_image` tool and optional multimodal vision — reuses the same trusted helpers |

**Officially supported recognition stack:**

1. **[Docling](https://github.com/docling-project/docling)** — **primary** unified OCR, layout, and table pipeline (default `engine=docling`).
2. **[PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR)** — lightweight fallback (`engine=paddle`; PP-OCR + PP-Structure).
3. **[Ultralytics](https://github.com/ultralytics/ultralytics)** — modern YOLO detection (objects, document blocks, custom weights).

Users may `pip install` anything else for ad hoc scripts. WriterAgent **documents, self-checks, and builds trusted helpers** around **Docling + PaddleOCR + Ultralytics**.

**Exposure model (in order):**

1. **Manual:** curated **Vision Helpers** in **Tools → Run Python Script…** (**Writer, Calc, Draw, and Impress** — Draw/Impress return text only; text-box insert deferred to **Phase 1b.2**).
2. **Setup:** Settings → Python venv path + **Test** for docling/rapidocr/paddle/ultralytics (**shipped**).
3. **Later:** one LLM tool (`analyze_image`) calling the same `run_vision` backend — not a separate CV stack.

**Manual OCR:** **WriterAgent → Run Python Script… → Vision Helpers → [Vision] extract_text** (Writer or Calc). Requires Settings → Python venv with Docling installed (PaddleOCR optional fallback).

---

## 2. User exposition (primary)

Recognition must be usable **without the chat sidebar** — offline, predictable, and debuggable — before any agent integration.

### 2.1 What exists today

| UI | Role for vision |
|----|-----------------|
| **WriterAgent → Settings → Python** | Venv path, exec timeout (user scripts only), **Test** button — reports scientific + **Vision Libraries** (OCR ready via Docling or Paddle; `paddleocr`/`paddle`/`ultralytics`/`skimage` optional) and a bottom **uv** then **pip** install footer for all Missing packages across groups |
| **WriterAgent → Run Python Script…** | Monaco editor ([`editor_host.py`](../../plugin/scripting/editor_host.py)) or legacy XDL dialog; **Analysis Helpers** (**Calc only**); **Vision Helpers** (**Writer, Calc, Draw, Impress**; Draw/Impress return-only) — `[Vision] extract_text`, `[Vision] extract_structure` via [`vision_templates.py`](../../plugin/vision/vision_templates.py), [`supports_vision_manual`](../../plugin/vision/vision_runner.py), and [`domain_registry.py`](../../plugin/scripting/domain_registry.py) (`origin="vision"`) |
| **Chat sidebar** | Text chat + remote **image generation** — **not** in-document OCR/recognition |
| **Settings → Image** tab | Image **generation** providers — unrelated to local OCR |

No graphic context menu or **Recognize Image…** menu item yet (optional follow-ons in §2.6).

### 2.2 Primary UX: Vision Helpers (shipped)

Mirror [**Analysis Helpers**](../calc/analysis-tools.md#1b-run-python-script--analysis-helpers-manual-calc-ux) ([`domain_registry.py`](../../plugin/scripting/domain_registry.py) `origin="vision"`, [`python_runner.py`](../../plugin/scripting/python_runner.py) vision fast path):

| Piece | Shipped |
|-------|---------|
| **Entry** | **WriterAgent → Run Python Script…** (already on menu for Writer/Calc/Draw/Impress) |
| **Picker section** | **Vision Helpers →** e.g. `[Vision] extract_text`, `[Vision] extract_structure`, … |
| **Templates** | [`vision_templates.py`](../../plugin/vision/vision_templates.py) calling `run_vision(...)`; kwargs include optional **`image_name`** (from `image_list`) |
| **Input** | User **selects an embedded graphic**, or sets **`image_name`** in params; host exports image bytes (see [§10 Error](#error)) |
| **Run** | Fast path in `execute_and_insert_result` → `run_trusted_vision` → [`run_vision`](../../plugin/scripting/client.py) |
| **App scope** | **Writer, Calc, Draw, Impress** — Vision Helpers when [`supports_vision_manual`](../../plugin/vision/vision_runner.py); Draw/Impress OCR is return-only (no insert). Text-box egress → **Phase 1b.2** |

**Monaco toolbar:** Phase 3 uses **`image_name` in template params** (empty = selection). A dedicated **Image:** toolbar field remains optional follow-on.

### 2.3 User workflow (Writer)

```text
1. Settings → Python → set venv path
2. In that venv: pip install "docling>=2.145" onnxruntime css-inline
   (Paddle-only fallback: pip install paddleocr paddlepaddle numpy — set params engine=paddle)
   (ultralytics not required until Phase 4 helpers)
3. Open a Writer document
4. Click one embedded image, or select a range that includes multiple images
   (intervening text in the range is ignored)
5. WriterAgent → Run Python Script… → Vision Helpers → [Vision] extract_text → Run
6. Recognized text is inserted immediately after each selected image
```

### 2.3b User workflow (Calc)

```text
1. Settings → Python → set venv path (same venv as analysis helpers)
2. pip install "docling>=2.145" onnxruntime css-inline
3. Open a Calc document with a cell-anchored embedded image
4. Click the image so it is selected (export source)
5. WriterAgent → Run Python Script… → Vision Helpers → [Vision] extract_text → Run
6. OCR output is written as a multi-cell report in free cells below the image's bottom edge
```

First Docling/Paddle model download uses the long trusted worker budget (Docling path full long, paddle slightly lower at the vision-specific value); not the user `scripting.python_exec_timeout`. Subsequent runs reuse the warm worker.

### 2.4 Applying results (host egress)

| Document | Phase | Behavior |
|----------|-------|----------|
| **Writer** | **1** | Insert pre-built **`html`** (Docling HTML) immediately after each selected graphic anchor |
| **Writer** | later | Optional **`image_set_properties`** description from OCR summary |
| **Calc** | **1b** | Insert **`html`** (Docling HTML) into cell below graphic anchor via [`insert_vision_html_into_calc`](../../plugin/calc/vision_egress.py) |
| **Draw / Impress** | **1b (return-only OCR)** | Chat tool + Run Python Script return text; text box insert near graphic → **Phase 1b.2** |

**Selection vs output anchor:** On **Writer**, select one **image**, multi-select graphics, or a **text range containing images**; OCR runs per graphic and HTML is inserted **after each** graphic (host collapses the selection before insert so a range selection cannot replace intervening text). On **Calc**, the selected graphic's **anchor cell** defines the sheet and column, and the insert starts in free cells below the graphic (see [§4b](#4b-phase-1b-calc-development-plan-shipped); the HTML path activates that sheet); the image must be cell-anchored (single graphic only).

Errors surface in the Monaco status line / msgbox — see [§11](#11-selection-and-error-ux).

### 2.5 Vision / OCR settings (modeless dialog)

Docling pipeline defaults live in a **separate modeless dialog**, not on the crowded Settings → Python tab.

| Launch | Role |
|--------|------|
| **WriterAgent → OCR settings…** menu | Opens [`VisionSettingsDialog`](../../extension/WriterAgentDialogs/) (one page, no tab strip); persisted as `vision.*` keys in `writeragent.json`. `worker_timeout_sec`, `artifacts_path`, and `force_full_page_ocr` are `writeragent.json`-only. |
| Settings → Python **Test** | [`run_venv_self_check_with_progress`](../../plugin/scripting/venv_diagnostics.py) reports OCR ready under **Vision Libraries** only when Docling (≥ 2.145), the configured `vision.ocr_backend` engine's packages/program from [`OCR_BACKENDS`](../../plugin/vision/vision_common.py), and css-inline are all present and importable (and for `nemotron`, `validate_runtime` + `CHECKPOINT_FILES` + `NemotronOCRV2` succeed), or, when Docling is not installed or older than 2.145, PaddleOCR and Paddle are both present, and css-inline is present; otherwise Missing (OCR). Prints an `OCR engine: <id>` line (except when ready with Paddle), the Docling version, Tesseract version and languages when installed, and a reason line for any installed package that fails to import (including an old Docling, which also triggers the upgrade footer when OCR is not ready). All `OCR_BACKENDS` engines (`rapidocr`, `onnxruntime`, `openvino`, `torch`, `easyocr`, `nemotron_ocr`, `ocrmac`, `tesseract` via `which` on `PATH` and its default install folders) are probed when present, and other engines are never counted as Missing; a present `nemotron_ocr` also runs Docling's `NemotronOcrModel.validate_runtime` with Docling's default `AcceleratorOptions()` and imports `CHECKPOINT_FILES` and `NemotronOCRV2`; when that fails, Test prints *Nemotron OCR cannot start in this venv: \<Docling's reason\>* (still never Missing unless `nemotron` is configured); paddle/ultralytics/skimage stay Optional (unless the configured engine needs `paddle`); global uv/pip footer for Missing packages (non-pip engines such as `tesseract`, `ocrmac`, and `nemotron_ocr` print their install hint instead) |

| Related Settings key | Role |
|---------------------|------|
| `scripting.python_venv_path` | Must point at venv with Docling (+ optional Paddle fallback; + Ultralytics when using detection helpers) |
| `scripting.python_exec_timeout` | User script limit only — Docling's budget is 300 s, or `document_timeout` + 60 s when that is larger (capped at 600); Paddle uses 120 s (see `scripting/client.py`). Hidden key `vision.worker_timeout_sec` still allows per-vision override. |

At OCR run time, [`merge_vision_params`](../../plugin/vision/vision_common.py) merges persisted `vision.*` defaults with template `params` (template wins on conflict). A missing, non-numeric, non-finite, or non-positive `document_timeout` in template params is treated as `0.0` (no limit) on both the host and Docling ([`docling_document_timeout`](../../plugin/vision/vision_common.py)). Docling's budget is 300 s, or `document_timeout` + 60 s when that is larger (capped at 600), and honors hidden key `vision.worker_timeout_sec` when set (explicit `worker_timeout_sec` wins; [`run_vision`](../../plugin/scripting/client.py)).

Schema source: [`plugin/vision/module.yaml`](../../plugin/vision/module.yaml); runtime loader: [`module_config_dialog.py`](../../plugin/chatbot/module_config_dialog.py); live preview job: [`vision_preview.py`](../../plugin/vision/vision_preview.py).

The dialog has four footer buttons: **Run**, **Preview**, **OK**, and **Cancel**.

- **Preview** previews the first selected image in the active document using the dialog's unsaved values (without saving to disk, inserting into the document, or deleting the image). It runs `extract_structure`, renders page 1 of a hidden Writer document (`5 mm` margins, `1600 px` wide via [`page_png.py`](../../plugin/writer/page_png.py)), and displays it in the scrollable preview pane. Status progresses through `Running…` → `Loading models…` → `Recognizing text…` → `Rendering preview…` → `Done: N characters.` (or ends with `No text detected.` or an error when OCR finds nothing or fails, clearing any earlier preview without rendering). Because LibreOffice UNO exposes no mouse-wheel listener for AWT controls, scrolling uses the vertical scrollbar (drag, arrows, page click, or keys when focused).
- **Run** runs `extract_structure` on the active Writer or Calc document's selected image(s) using the dialog's unsaved values (without saving to disk), inserts the result(s) into the document (honoring live `delete_image_after_insert` on successful insert; in Calc, an unnamed selected image is deleted too), keeps the dialog open, and reports status (`Running…` → `Loading models…` → `Recognizing text…` → `Inserting…` → `Inserted: N characters.` or `Inserted N images.`, counting only images that had content; or `No text detected.` when OCR finds nothing, inserting nothing and keeping the image). When `delete_image_after_insert` is enabled and the Writer document is recording changes, Writer text graphics are deleted as tracked changes; if LibreOffice cannot record deleting the picture (for example a drawing-shape picture or a protected picture), the image is kept and the status appends `Image kept because LibreOffice cannot record deleting it as a tracked change.`. On Draw/Impress, Run fails fast and directs the user to **Preview**.
- **OK** saves settings and closes the dialog (cancelling any in-flight Run or Preview).
- **Cancel** discards unsaved edits, cancels any in-flight Run or Preview (preventing any pending insert/delete), and closes the dialog.

### 2.6 Optional follow-on UX (not Phase 1)

| Idea | Priority |
|------|----------|
| Context menu on graphic → **Extract text from image** | Nice; same fast path as `[Vision] extract_text` |
| **WriterAgent → Recognize Image…** dedicated menu | Optional shortcut to Run Python Script with vision template preloaded |
| README user-facing blurb | Defer until Phase 1 ships |

### 2.7 What comes after user exposition

Only after Vision Helpers work end-to-end:

- **LLM OCR (partial — shipped):** `delegate_to_subagent(domain="vision")` + [`image_extract_structure`](../../plugin/vision/vision_tools.py) when venv stack is ready ([§18](#18-llm-access))
- **`analyze_image` multi-helper tool** (remaining Phase 6)
- Chat sidebar sending crops to multimodal models

The agent must not become the only way to run OCR.

---

## 3. Current code state (grounded)

Mirror [../calc/analysis-sub-agent.md § Current Code State](../calc/analysis-sub-agent.md). **Read these files before implementing Phase 1.**

### Shipped (patterns to copy)

| Area | Files |
|------|--------|
| **Vision trusted stack + host wiring** | [`vision.py`](../../plugin/vision/venv/vision.py) (dispatcher), [`vision_docling.py`](../../plugin/vision/venv/vision_docling.py) (Docling default), [`vision_paddle.py`](../../plugin/vision/venv/vision_paddle.py) (fallback), [`vision_common.py`](../../plugin/vision/vision_common.py), [`client.run_vision`](../../plugin/scripting/client.py), [`vision_runner.py`](../../plugin/vision/vision_runner.py) (`resolve_vision_image`, `run_and_insert_vision_for_selection`, `supports_vision_manual`), [`vision_templates.py`](../../plugin/vision/vision_templates.py), [`vision_egress.py`](../../plugin/vision/vision_egress.py) (Writer) |
| Image export (selection + name) | [`export_graphic_object_to_bytes`](../../plugin/writer/images/image_tools.py), [`resolve_vision_image`](../../plugin/vision/vision_runner.py), [`graphic_objects_in_selection`](../../plugin/doc/visual_helpers.py), [`find_image`](../../plugin/doc/visual_helpers.py) |
| Run Python vision fast path | [`python_runner.py`](../../plugin/scripting/python_runner.py) — `insert_vision_result` (Writer + Calc) |
| Calc vision egress | [`plugin/calc/vision_egress.py`](../../plugin/calc/vision_egress.py) — `calc_output_anchor_from_graphic`, `insert_vision_html_into_calc` |
| HTML export (Docling / Paddle) | [`vision_docling.py`](../../plugin/vision/venv/vision_docling.py) (`export_docling_to_html`), [`vision_paddle.py`](../../plugin/vision/venv/vision_paddle.py) (`html_from_paddle_regions`, `html_from_paddle_structure`), [`vision_html_export.py`](../../plugin/vision/venv/vision_html_export.py) (`prepare_html_for_lo_import`, **css-inline** required; heading/body/table/MathML augment) |
| Script picker (Writer, Calc, Draw, Impress) | [`domain_registry.py`](../../plugin/scripting/domain_registry.py) (`origin="vision"`, [`supports_vision_manual`](../../plugin/vision/vision_runner.py)), [`document_scripts.py`](../../plugin/scripting/document_scripts.py) |
| Monaco built-in guards | [`scripts_manager.js`](../../plugin/contrib/scripting/assets/editor/scripts_manager.js) — Attach/Save/Delete disabled for `origin === "vision"` |
| Analysis trusted stack (reference) | [`analysis.py`](../../plugin/scripting/analysis.py), [`client.py`](../../plugin/scripting/client.py), [`helper_domain.py`](../../plugin/scripting/helper_domain.py) (`run_domain`) |
| Calc analysis egress | [`analysis_egress.py`](../../plugin/calc/analysis_egress.py) — `is_analysis_result`, `insert_analysis_result_into_calc` |
| **Vision LLM tools (partial)** | [`vision_tools.py`](../../plugin/vision/vision_tools.py) (`image_extract_structure`), [`vision_availability.py`](../../plugin/vision/vision_availability.py) (venv gating), [`ToolWriterVisionBase`](../../plugin/writer/specialized_base.py) / [`ToolCalcVisionBase`](../../plugin/calc/base.py) |
| Tests | [`test_vision*.py`](../../tests/vision/), [`test_vision_tools.py`](../../tests/vision/test_vision_tools.py), [`test_python_runner_vision.py`](../../tests/scripting/test_python_runner_vision.py), [`test_vision_egress.py`](../../tests/calc/test_vision_egress.py), [`test_format_uno.py`](../../tests/writer/test_format_uno.py), [`test_vision_graphic_insert_uno.py`](../../tests/writer/test_vision_graphic_insert_uno.py), [`test_vision_ocr_mock_uno.py`](../../tests/writer/test_vision_ocr_mock_uno.py) (Writer UNO: patches host `run_vision`, unique OCR tokens, document order with text between images; no Docling/Paddle in CI), [`test_document_scripts.py`](../../tests/scripting/test_document_scripts.py) (vision section tests) |

### Gaps (post–Phase 3)

| Gap | Notes |
|-----|--------|
| Draw/Impress text-box egress | **Phase 1b.2** (deferred; return-only Vision Helpers shipped) |
| Monaco **Image:** toolbar field | Optional; `image_name` in params works today |
| Context menu / **Recognize Image…** shortcut | Optional (§2.6) |
| `analyze_image` multi-helper LLM tool | **Phase 6** remainder (§18) |
| Multimodal chat image parts | **Phase 6** remainder (§18.2) |

---

## 4. Phase 1 development plan (agent handoff)

**Goal:** Writer + **`extract_text`** only. **Do not** register chat tools or implement Calc/Draw egress in Phase 1.

### 4.1 Sequence

```mermaid
sequenceDiagram
  participant User
  participant RPS as RunPythonScript
  participant Host as python_runner
  participant Export as vision_runner
  participant VC as scripting.client
  participant Venv as vision.py

  User->>RPS: Vision Helpers extract_text Run
  RPS->>Host: ScriptFacts.first_run_spec("run_vision")
  Host->>Export: run_trusted_vision (resolve_vision_image)
  Export-->>Host: PNG bytes
  Host->>VC: run_vision spec image context
  VC->>Venv: fixed stub IPC
  Venv-->>VC: JSON result
  VC-->>Host: html regions metrics
  Host->>Host: insert_vision_result
  Host->>User: insert_content_at_position / insert_cell_html_rich
```

### 4.2 New modules (create)

| File | Role |
|------|------|
| [`plugin/vision/venv/vision.py`](../../plugin/vision/venv/vision.py) | Dispatcher (`run_vision`, `_dispatch_helper`, `_apply_paddle_fallback`) delegating `extract_text` / `extract_structure` to `vision_docling.py` (default) and `vision_paddle.py` (fallback / `engine=paddle`); `HELPER_NAMES` lives in [`vision_common.py`](../../plugin/vision/vision_common.py) |
| [`plugin/scripting/client.py`](../../plugin/scripting/client.py) | Host entry `run_vision`; fixed stub IPC like analysis |
| [`plugin/vision/vision_templates.py`](../../plugin/vision/vision_templates.py) | Calls `run_vision(...)`; Phase 1 template: **`extract_text` only** |
| [`plugin/vision/vision_runner.py`](../../plugin/vision/vision_runner.py) | `resolve_vision_image(ctx, doc, image_name, graphic=None)`, `run_trusted_vision(...)` — host-side export + RPC |
| [`plugin/vision/vision_egress.py`](../../plugin/vision/vision_egress.py) | `is_vision_result`, `vision_html_from_result`, `insert_vision_result` |

**Host RPC (`run_vision` in [`client.py`](../../plugin/scripting/client.py)) — match analysis pattern:**

```python
_VISION_STUB = """\
from plugin.vision.venv.vision import run_vision as _run
result = _run(data["spec"], data.get("image"), data.get("context") or {})
"""
```

### 4.3 Files to modify

| File | Change |
|------|--------|
| [`document_scripts.py`](../../plugin/scripting/document_scripts.py) / [`domain_registry.py`](../../plugin/scripting/domain_registry.py) | Vision picker domain (`origin="vision"`, `[Vision] ` prefix) gated on [`supports_vision_manual`](../../plugin/vision/vision_runner.py); wire `build_xdl_script_picker_state` / `build_scripts_list_message` / `resolve_script_picker_entry` |
| [`python_runner.py`](../../plugin/scripting/python_runner.py) | Before generic venv run: if `ScriptFacts.first_run_spec("run_vision")` → export bytes → `run_trusted_vision` → `insert_vision_result` (Writer or Calc) |
| [`sandbox.py`](../../plugin/scripting/sandbox.py) | Add `plugin.vision.venv.vision` |
| [`scripts_manager.js`](../../plugin/contrib/scripting/assets/editor/scripts_manager.js) | `isBuiltInVision = currentOrigin === "vision"`; disable Attach like analysis |

### 4.4 Host image wire format

Worker `data=` dict passed to the fixed stub:

```python
payload = {
    "spec": {"helper": "extract_text", "params": {}},
    "image": image_bytes,  # raw bytes, NOT base64
    "context": {"source": "selection"},
}
```

The host finds the graphic and exports its image bytes (see [§10 Error](#error)) in [`resolve_vision_image`](../../plugin/vision/vision_runner.py) (`image_name`, or the selected graphic when it is empty). Its errors are in the [§10](#10-extract_text-result-json-normative) table.

### 4.5 PaddleOCR in `vision.py`

- **Lazy-init** one `PaddleOCR` instance per warm worker process (module-level singleton; reset on worker respawn).
- **Internal `params.lang` mapping** (`paddle_lang_code` and `_PADDLE_LANG_ALIASES` in [`vision_paddle.py`](../../plugin/vision/venv/vision_paddle.py), default `"en"` when empty): takes the first non-empty comma entry, strips any `iso:` prefix, and ignores case. Only `-` separates BCP-47 subtags (`_` is preserved for PP-OCR codes such as `rs_latin` and `chinese_cht`). Known aliases map to PP-OCR codes (for example `zh-TW` → `chinese_cht`, `zh` → `ch`, `ja` → `japan`, `sr-Latn` → `rs_latin`; see `_PADDLE_LANG_ALIASES` for the full table). `ka` in any form (`ka`, `ka-GE`, `ka-Geor`) is Georgian and unsupported, while Kannada is `kn`; other tags drop their region (`en-US` → `en`). `latin`, `cyrillic`, `arabic`, and `devanagari` pass through for 2.x and are rejected by 3.x as `OCR_LANGUAGE_UNSUPPORTED`. When PaddleOCR raises `ValueError("No models are available for...")` (or Georgian `ka` is given), `vision_paddle.py` returns `OCR_LANGUAGE_UNSUPPORTED`.
- Use current PaddleOCR 3.x Python API. Construct `PaddleOCR(use_angle_cls=True, lang=...)` and `PPStructureV3(...)` without `show_log` (3.x / PaddleX rejects it; 2.x defaults it off). Call 3.x `predict(image)` — `ocr(image, cls=True)` forwards `cls` into keyword-only `predict` and raises `TypeError`. 2.x still uses `ocr(image, cls=True)`.
- **3.x Result parsing** ([`vision_paddle.py`](../../plugin/vision/venv/vision_paddle.py)): `ocr` / `predict` returns a Result whose `.json` is `{"res": {rec_texts, rec_scores, rec_polys}}`, not the 2.x `[[box, (text, score)], ...]` line list. PPStructureV3 pages are the same wrapper with `parsing_res_list` (`block_label`, `block_content`, `block_bbox`) and `table_res_list[].pred_html`. Both 3.x and 2.x shapes parse. Missing `PPStructureV3` is `PADDLEOCR_UNAVAILABLE`.
- Map engine output → [§10](#10-extract_text-result-json-normative) (`html`, `full_text`, `regions`, `metrics`).
- **`ImportError` / missing paddle:** log the traceback and return `{"status": "error", "code": "PADDLEOCR_UNAVAILABLE", "details": {"import_error": <root>}, ...}` with the root import error in `message` — do not raise uncaught from venv for missing pip packages or broken transitive dependencies (e.g. `cv2` / `libGL.so.1`).

**CI / tests:** Mock `PaddleOCR` in [`tests/vision/venv/test_vision.py`](../../tests/vision/venv/test_vision.py); **`make test` must not download models or require paddle installed.**

### 4.6 Tests to add (Phase 1)

| File | Covers |
|------|--------|
| `tests/vision/test_vision_templates.py` | Template coverage, `run_vision` call generation |
| `tests/vision/venv/test_vision.py` | `run_vision` / `_extract_text` with mocked Paddle |
| `tests/vision/test_vision_egress.py` | `is_vision_result`, `vision_html_from_result`, `insert_vision_result` |
| `tests/scripting/test_python_runner_vision.py` | Fast path in `execute_and_insert_result` (mock export + RPC + insert) |
| `tests/scripting/test_document_scripts.py` | `test_build_scripts_list_includes_vision_section_for_writer` (mirror analysis Calc test) |

---

## 4b. Phase 1b Calc development plan (shipped)

**Goal:** Same `[Vision] extract_text` helper on **Calc** — export selected graphic, run trusted OCR, write formatted sheet output.

### Delivered

| File | Role |
|------|------|
| [`plugin/calc/vision_egress.py`](../../plugin/calc/vision_egress.py) | `calc_output_anchor_from_graphic`, `insert_vision_html_into_calc` |
| [`plugin/vision/vision_runner.py`](../../plugin/vision/vision_runner.py) | `supports_vision_manual(doc)` → Writer or Calc |
| [`document_scripts.py`](../../plugin/scripting/document_scripts.py) | Vision Helpers picker gated on `supports_vision_manual` |
| [`python_runner.py`](../../plugin/scripting/python_runner.py) | Vision fast path branches Writer vs Calc; generic venv fallback routes `is_vision_result` on Calc |

**Output anchor:** selected graphic's **`Anchor` cell** → insert starts **in that column on the graphic's own sheet, at the first row whose top is at or below the graphic's bottom edge (from `BoundRect`, so rotation counts); the HTML path activates that sheet** (`NO_OUTPUT_ANCHOR` if not cell-anchored). When any cell from that row down holds a value, date, text or formula in the columns the output uses (widened to include every merged area those cells touch), the insert starts two rows below the last such cell, where a merged cell counts down to its bottom row. The number of columns is the widest entry in `result["tables"]`, at least 1. When that start row is past the last row of the sheet, the insert fails with an error saying there are no free rows below the image.

**Leading `=`:** `insert_vision_html_into_calc` puts `&nbsp;` before an `=` that starts a cell or paragraph (`td`, `th`, `p`, `h1`–`h6`, `li`, `pre`, `code`, `div`, `caption`, `figcaption`, also after markup such as `<b>` or `<span>`), so Calc stores that text instead of a formula. Other values are read as in any pasted table (`00123` becomes `123`).

### Phase 1b.2 (next)

Draw/Impress: extend `supports_vision_manual` with `is_draw`; minimal `TextShape` insert near selected graphic — not generic `insert_result_into_draw`.

### Tests

[`tests/calc/test_vision_egress.py`](../../tests/calc/test_vision_egress.py); extended [`test_python_runner_vision.py`](../../tests/scripting/test_python_runner_vision.py) and [`test_document_scripts.py`](../../tests/scripting/test_document_scripts.py).

---

## 4c. Phase 3 development plan (shipped)

**Goal:** **`extract_structure`** (PP-Structure) on Writer + Calc, plus export by **`image_name`** in template params.

### Delivered

| File | Role |
|------|------|
| [`plugin/vision/venv/vision.py`](../../plugin/vision/venv/vision.py) | Dispatches `extract_structure` to `vision_docling.py` (default) and `vision_paddle.py` (lazy `PPStructureV3` singleton / fallback); normative JSON ([§10b](#10b-extract_structure-result-json-normative)) |
| [`plugin/vision/vision_runner.py`](../../plugin/vision/vision_runner.py) | `resolve_vision_image`, `export_graphic_object_to_bytes` reuse from [`image_tools.py`](../../plugin/writer/images/image_tools.py) |
| [`plugin/vision/vision_templates.py`](../../plugin/vision/vision_templates.py) | `[Vision] extract_structure`; default param `image_name` |
| [`plugin/vision/vision_egress.py`](../../plugin/vision/vision_egress.py) | `insert_vision_result`, `vision_html_from_result` |
| [`plugin/vision/venv/vision_html_export.py`](../../plugin/vision/venv/vision_html_export.py) | Shared HTML prep for LO import; Docling export in [`vision_docling.py`](../../plugin/vision/venv/vision_docling.py), Paddle HTML builders in [`vision_paddle.py`](../../plugin/vision/venv/vision_paddle.py) |
| [`plugin/calc/vision_egress.py`](../../plugin/calc/vision_egress.py) | `insert_vision_html_into_calc` (rich HTML in cell below anchor) |
| [`plugin/writer/images/image_tools.py`](../../plugin/writer/images/image_tools.py) | `export_graphic_object_to_bytes` |

**Image resolution:** [`find_image`](../../plugin/doc/visual_helpers.py) resolves explicit kept `graphic` first (discovered for a Calc/Draw/Impress image), else `image_name` via [`get_graphic_object_by_name`](../../plugin/doc/visual_helpers.py) (`IMAGE_NOT_FOUND` on miss), else `selected_graphic_object` (`NO_IMAGE_SELECTED` when empty). A selected Writer header, footer, or repeated-heading layout copy is mapped to its master before export. Graphic names are matched exactly as stored, and only user-typed `image_name` values are trimmed, at the tool and runner entry points.

**First PP-Structure run:** uses `VISION_WORKER_TIMEOUT_SEC` (same as OCR model download).

### Tests

Extended [`test_vision.py`](../../tests/vision/venv/test_vision.py), [`test_vision_runner.py`](../../tests/vision/test_vision_runner.py), [`test_vision_templates.py`](../../tests/vision/test_vision_templates.py), [`test_vision_egress.py`](../../tests/vision/test_vision_egress.py), [`test_vision_egress.py`](../../tests/calc/test_vision_egress.py) (Calc), [`test_python_runner_vision.py`](../../tests/scripting/test_python_runner_vision.py), [`test_document_scripts.py`](../../tests/scripting/test_document_scripts.py).

---

## 5. Use cases

| Use case | User path (primary) | Agent path (later) |
|----------|---------------------|-------------------|
| OCR on scan / screenshot | Vision Helpers → `extract_text` (**Writer, Phase 1**) | `analyze_image` + `source=selection` |
| Tables in raster image → Calc | Vision Helpers → `extract_structure` (**Phase 3 — shipped**) | same helper via tool |
| Alt text from visible text | `extract_text` → description (**later**) | optional |
| Find logos / UI elements | `detect_objects` (Phase 4) | same |
| “What does this diagram *mean*?” | — | LLM vision ([§18](#18-llm-access-deferred)) |
| Draw/Impress **vector** slides | LO-DOM [`get_tree`](../writer/lo-dom-semantic-tree.md) | structure; layout QA uses [`image_get`](../../plugin/writer/get_image.py) `page=N` (0-based; unified with `slide_list` / `get_tree`; vision screenshot, not a tree replacement) |

---

## 6. Host vs venv split

### Host (shipped today)

| Capability | Entry point |
|------------|-------------|
| Export selection or named graphic to PNG | [`resolve_vision_image`](../../plugin/vision/vision_runner.py) + [`find_image`](../../plugin/doc/visual_helpers.py) |
| List in-document graphics | [`image_list`](../../plugin/writer/images/images.py) |
| Metadata | [`image_get_info`](../../plugin/writer/images/images.py) |
| Return a viewable image to the model | [`image_get`](../../plugin/writer/get_image.py) — an embedded graphic by name, the current selection, or `page=<n>` (0-based) to render a whole page as PNG (Writer: `writer_png_Export`; Draw/Impress: `GraphicExportFilter` on the draw page) |
| Insert / replace / delete | [`image_tools.py`](../../plugin/writer/images/image_tools.py) |
| Remote **generation** | [`image_generate`](../../plugin/writer/images/images.py) |

**Phase 3 host work (shipped):** export by graphic name; structure egress on Writer + Calc.

**Phase 1b.2 (deferred):** Draw/Impress egress.

### Venv (planned)

| Module | Role |
|--------|------|
| [`plugin/vision/venv/vision.py`](../../plugin/vision/venv/vision.py) | Trusted helpers |
| [`plugin/scripting/client.py`](../../plugin/scripting/client.py) | Host `run_vision` RPC |
| [`plugin/vision/vision_templates.py`](../../plugin/vision/vision_templates.py) | Run Python Script templates |
| [`plugin/vision/vision_runner.py`](../../plugin/vision/vision_runner.py) | Host-side export + `run_trusted_vision` |

---

## 7. Supported libraries

### 7.1 Primary: Docling + Paddle fallback + Ultralytics

| # | Library | Install | Role |
|---|---------|---------|------|
| **1** | **Docling** | `pip install "docling>=2.145" onnxruntime css-inline` | **Default** OCR, layout, tables — `engine=docling` |
| **2** | **PaddleOCR** | `pip install paddleocr paddlepaddle numpy` | Lightweight fallback — `engine=paddle` |
| **3** | **Ultralytics** | `pip install ultralytics` | YOLO detection — **Phase 4+** helpers only |

Primary install (Docling default):

```bash
pip install "docling>=2.145" onnxruntime css-inline
```

Paddle-only fallback:

```bash
pip install paddleocr paddlepaddle numpy
```

Full stack:

```bash
pip install "docling>=2.145" onnxruntime css-inline paddleocr paddlepaddle ultralytics
```

Helpers degrade with `DOCLING_UNAVAILABLE` / `PADDLEOCR_UNAVAILABLE` / `OCR_BACKEND_UNAVAILABLE` / `OCR_MODELS_MISSING` / `YOLO_UNAVAILABLE` and messages pointing to **Settings → Python**.

Template params for OCR research (keyword arguments of the `run_vision(...)` call):

| Param | Default | Values |
|-------|---------|--------|
| `engine` | `"docling"` | `"docling"` \| `"paddle"` |
| `ocr_backend` | `"rapidocr"` | `"rapidocr"`, `"rapidocr_openvino"`, `"rapidocr_paddle"`, `"rapidocr_torch"`, `"easyocr"`, `"tesseract"` (Tesseract command line), `"ocrmac"`, `"nemotron"` |
| `format` | `"auto"` | `"auto"` \| `"image"` \| `"pdf"`. `auto` sniffs `%PDF` so vector PDFs use Docling's PDF backend instead of IMAGE OCR |
| `ocr_mode` | derived | `"full_page"` forces RapidOCR `OcrMode.FULL_PAGE`. Images default to full-page OCR; PDFs keep native text (`do_ocr=True` still OCRs scanned pages) |
| `quality` | `"balanced"` | `"fast"` \| `"balanced"` \| `"accurate"`. Maps to `rapidocr_model_size` (`tiny`/`small`/`medium`, using `small` for Japanese) and `ocrmac_recognition` (`fast`/`accurate`/`accurate`); other engines ignore it |
| `rapidocr_model_size` | from `quality` (`"small"`) | Per-run override (`"tiny"` \| `"small"` \| `"medium"`; wins over `quality`). Applies to `rapidocr*` backends and PP-OCRv6 languages only (other languages ignore it). Explicit `tiny` with Japanese returns `INVALID_PARAM` |
| `ocrmac_recognition` | from `quality` (`"accurate"`) | Per-run override (`"accurate"` \| `"fast"`; wins over `quality`). Applies to `ocrmac` only; bad values return `INVALID_PARAM` |
| `fallback_engine` | `true` | When Docling is missing (`DOCLING_UNAVAILABLE`) or older than 2.145 (`DOCLING_API_MISMATCH`), fall back to Paddle if it is installed |

OCR language is not a user or tool parameter: the host (`_resolve_locale_candidates` in [`vision_runner.py`](../../plugin/vision/vision_runner.py)) always derives internal `params.lang` from the character locale of text near the image (Writer anchor/adjacent paragraph, populated Calc anchor cell, or Draw/Impress sibling text on the graphic's page/group, using `CharLocaleAsian`/`CharLocaleComplex` for CJK/CTL text), falling back to the graphic's `CharLocale`, LibreOffice's UI locale, and `"en"`. If the OCR engine rejects a candidate with `OCR_LANGUAGE_UNSUPPORTED`, the host retries with the next candidate in that chain and notes the fallback in the result message, warnings, and the Preview and Run dialog status. Region tags such as `zh-TW` are preserved; Docling adds its `iso:` prefix to BCP-47 tokens and Paddle maps them to PP-OCR codes (§4.5). Any leftover `vision.lang` config key or caller `params.lang` is ignored.

`text_score` (Settings, default `0.5`, range `0.0`–`1.0`) is passed as `text_score` to `rapidocr*` backends and as `confidence_threshold` to `easyocr` (ignored by the other engines), and is part of the Docling converter cache key. For `rapidocr*` backends, the detection box threshold (`Det.box_thresh`, sent through Docling's `rapidocr_params`) also follows `text_score` clamped to `0.3`–`0.5`, so the default and stricter settings keep RapidOCR's `0.5` and lower settings recover faint boxes down to `0.3`; `unclip_ratio` stays at RapidOCR's default `1.6`. `0.0` is a real OCR threshold and gets its own converter; it is not treated as unset and reused as `0.5`. `rapidocr_model_size` and `ocrmac_recognition` are also part of the converter cache key; `rapidocr_model_size` applies to `rapidocr*` backends only, and `ocrmac_recognition` applies to `ocrmac` only.

WriterAgent requires Docling ≥ 2.145 (released 2026-10-29). Vision checks the installed `docling` / `docling-slim` metadata before building a pipeline and returns `DOCLING_API_MISMATCH` naming the version plus `pip install -U "docling>=2.145"`. Real-Docling tests in `tests/vision/venv/test_vision_docling.py` skip when Docling is missing or older than 2.145.

Success payloads may include `metrics.engine`, `metrics.ocr_backend`, and `metrics.input_format` (`image` or `pdf`) for provenance.

**Writer insert stays HTML, not PDF.** Docling 2.x exports HTML / markdown / JSON — it does not generate a PDF to paste back. LibreOffice's PDF import lands in Draw (or as a graphic), not as editable Writer tables. Corpus checks (Apple 10-K page 34) show Docling HTML already carries `colspan` and correct figures; the quality win is feeding **PDF bytes** into Docling and preserving those spans on the Calc grid.

**`extract_structure` vs `extract_text`:** both convert with table structure on. `extract_structure` is the better Calc path (native cells + merged spans). `extract_text` now also returns `tables[]` so the JSON is not a dead end.

Verification fixtures: [`tests/fixtures/ocr_verification_corpus/`](../../tests/fixtures/ocr_verification_corpus/).

### 7.2 Why not OpenCV / Tesseract / EasyOCR as defaults?

| Legacy choice | Issue for LO embedded images |
|---------------|-------------------------------|
| **OpenCV** | Classical CV — not where document OCR/layout moved; weak vs Paddle on structured docs |
| **Tesseract** | Fast on clean scans; lower accuracy on invoices/tables/screenshots vs Paddle/Surya; separate OS binary |
| **EasyOCR** | Stale maintenance; heavy PyTorch; outperformed by PaddleOCR/RapidOCR in 2025–2026 comparisons |

OpenCV is allowed by default in the LLM sandbox for ad hoc scripts; **new trusted code should prefer scikit-image** for classical segmentation when needed.

### 7.3 scikit-image — optional third tier

| Question | Answer |
|----------|--------|
| One of the supported pair? | **No** — processing, not recognition |
| Use inside trusted helpers? | **Yes**, optionally — morphology, watershed, `regionprops` |
| Self-check? | Optional; graceful skip if absent (like `fg-data-profiling` for analysis) |
| Sandbox blocklist? | Not required for trusted modules |

### 7.4 Surya

No Surya OCR backend; Docling's `surya_ocr2_5` VLM preset is a separate, undecided engine path.

### 7.5 Docling vs native PaddleOCR

Docling does **not** ship native PaddleOCR; it uses **[RapidOCR](https://github.com/RapidAI/RapidOCR)** with a **`paddle` backend** (`ocr_backend=rapidocr_paddle`) that runs the same model family. For direct PP-OCR API access, set `engine=paddle`. A custom Docling `BaseOcrModel` plugin wrapping PaddleOCR is a possible future research add-on.

### 7.6 OCR research quick reference

| Goal | Params / install |
|------|------------------|
| Default (Docling + RapidOCR ONNX) | defaults — `pip install "docling>=2.145" onnxruntime css-inline` |
| Speed vs accuracy (RapidOCR) | `quality=fast\|accurate` (or `rapidocr_model_size=tiny\|medium`) |
| RapidOCR with OpenVINO / Paddle / PyTorch | `ocr_backend=rapidocr_openvino` / `rapidocr_paddle` / `rapidocr_torch` + matching engine package |
| EasyOCR / Tesseract CLI | `ocr_backend=easyocr` (`pip install easyocr`) or `ocr_backend=tesseract` (Tesseract on `PATH`, or in `C:\Program Files\Tesseract-OCR`, `/opt/homebrew/bin`, `/usr/local/bin`, `/opt/local/bin`) |
| Apple macOS Vision / NVIDIA Nemotron | `ocr_backend=ocrmac` (`pip install ocrmac`, macOS) or `ocr_backend=nemotron` (`pip install nemotron-ocr` in a Linux x86_64 CUDA venv you set up; see notes) |
| Lightweight Paddle-only | `engine=paddle`; `pip install paddleocr paddlepaddle` |

**Tesseract CLI notes:** Docling runs one OSD subprocess and one OCR subprocess per OCR region, so full-page OCR (the image default) is the cheap mode. Each `lang` needs its `traineddata`, and `osd` avoids per-region OSD errors; when the OSD pass fails (for example, missing `osd.traineddata`), Docling logs an error and carries on with the unrotated image, so a missing `osd` file quietly means no rotation fixing. The tessdata dir is not configurable because Docling lists languages from Tesseract's default dir (`tesseract_ocr_cli_model.py:_set_languages`).

**EasyOCR notes:** Every language in `lang` must share one recognition model: Latin-script languages mix freely; Japanese, Korean, Simplified and Traditional Chinese, Thai, Tamil, Telugu and Kannada each pair only with English; Cyrillic, Arabic, Devanagari and Bengali each mix within their own group plus English; other mixes return `INVALID_PARAM` (EasyOCR `Reader.setModelLanguage`). With device fixed to `auto`, Docling turns the GPU on when one is available (`decide_device`). Models download on first use to `~/.EasyOCR/model` (or `EASYOCR_MODULE_PATH`). With `artifacts_path` set, models are read from `<artifacts_path>/EasyOcr` with downloads off — prefetch with `docling-tools models download easyocr --easyocr-lang de -o <artifacts_path>`. When the `easyocr` package is present but a dependency does not import, the result is `OCR_BACKEND_UNAVAILABLE` naming the missing module, with no Paddle fallback.

**Apple Vision (ocrmac) notes:** Runs on device, needs no model download, and requires macOS with `pip install ocrmac` (pyobjc Vision). Off macOS the result is `OCR_BACKEND_UNAVAILABLE` at pre-flight. `lang` tags are matched to Vision's list (`en` → `en-US`, `zh-TW` → `zh-Hant`); that list depends on the macOS version and `ocrmac_recognition`, and `fast` reads fewer languages. Unknown languages return `OCR_LANGUAGE_UNSUPPORTED`. `text_score` is ignored. A broken `ocrmac`/pyobjc install, or Vision reporting no recognition languages, returns `OCR_BACKEND_UNAVAILABLE` with no Paddle fallback.

**NVIDIA Nemotron OCR notes:** Nemotron runs in a separate venv the user creates and points Settings → Python at. Off Linux the result is `OCR_BACKEND_UNAVAILABLE` at pre-flight; the dialog hides Nemotron there unless it is the saved engine. WriterAgent only needs that venv's python binary and never checks its Python version. Docling 2.151 checks for Linux x86_64, Python 3.12, a CUDA 13 build of PyTorch, and a CUDA device (`NemotronOcrModel.validate_runtime`), then imports `CHECKPOINT_FILES` and `NemotronOCRV2`. A venv that fails any check, or has a broken `nemotron_ocr`, returns `OCR_BACKEND_UNAVAILABLE` with Docling's reason and no Paddle fallback. Settings → Python → Test runs those same checks (with Docling's default `AcceleratorOptions()`) and prints the same reason. Install with `pip install nemotron-ocr`, or `docling-slim[feat-ocr-nemotron]` (the `docling` meta-package has no such extra, although Docling's own message names one). For `lang`, `en` / `english` pick the English recognizer, `zh`, `zh-TW`, `ja`, `ko`, `ru`, or `multilingual` pick the multilingual one, other Latin-script languages use the English recognizer with a Docling log warning, and only the first `lang` entry is used. Weights `nvidia/nemotron-ocr-v2` download on first use; for offline use, run `docling-tools models download nemotron_ocr_v2 -o <artifacts_path>` (a missing artifact folder returns `OCR_MODELS_MISSING`). `text_score` is ignored.

### 7.7 Other packages (mention only)

| Package | Stance |
|---------|--------|
| **RapidOCR** | Lightweight ONNX Paddle fork — constrained machines |
| **Pillow** | Redundant with LO `GraphicProvider` export |
| **docTR, CLIP, local transformers vision** | Semantic tasks → prefer **LLM vision API** ([§18](#18-llm-access-deferred)) |

### 7.8 Modeless Vision / OCR settings dialog

| Piece | Location |
|-------|----------|
| Config schema + tabs | [`plugin/vision/module.yaml`](../../plugin/vision/module.yaml) (`settings_tab: false`, `config_dialog`) |
| Generated XDL | `VisionSettingsDialog.xdl` via `make manifest` / [`manifest_xdl.py`](../../scripts/manifest_xdl.py) |
| Menu entry | [`extension/Addons.xcu`](../../extension/Addons.xcu) → `vision.open_settings` in [`main.py`](../../plugin/main.py) |
| Dialog runtime | [`module_config_dialog.py`](../../plugin/chatbot/module_config_dialog.py) — populate/apply `vision.*`, modeless `setVisible(True)`, `_PreviewPane` + Run/Preview jobs |
| Preview / Run jobs | [`vision_preview.py`](../../plugin/vision/vision_preview.py) — `load_models` warm-up + `extract_structure` + hidden Writer page 1 render (`run_vision_preview`) or Writer/Calc insert (`run_vision_insert`) |

**WriterAgent → OCR settings…** (one page, no tab strip) holds `ocr_backend` (engines incompatible with the current OS are hidden when the dialog opens unless already saved in config), `quality`, `text_score`, `document_timeout` (default `240` s), and `delete_image_after_insert`. Hidden (`internal: true`) keys include `images_scale` (layout/page-image scale; Docling OCR uses its own `3.0`x crop scale), `worker_timeout_sec`, `artifacts_path`, and `force_full_page_ocr`. Template `[Vision]` scripts can still override individual params per run (including `rapidocr_model_size` and `ocrmac_recognition`, which win over `quality`). The remaining pipeline options are fixed: rotated-text re-read on (`detect_orientation=True`), detection box threshold coupled to `text_score` (0.3–0.5), accurate tables with cell matching, Heron layout, orphan clusters kept, formula and code enrichment on, and device `auto`. Before OCR, both Preview and Run (`_make_load_models_hook`) send `LOAD_MODELS_HELPER` (`"load_models"`) with the exact OCR params, once per run while params match; `vision_docling.load_models` calls `converter.initialize_pipeline(...)` on the single-entry `_converter_cache` so the subsequent OCR call reuses the loaded models, downloading CodeFormulaV2 (about 611 MB) on first use; offline `artifacts_path` bundles must contain it (the default `docling-tools models download` does), and without it OCR fails with `OCR_MODELS_MISSING`.

---

## 8. Architecture

```mermaid
flowchart TB
  subgraph userUX [User exposition first]
    Settings[Settings Python venv Test]
    RPS[Run Python Script Vision Helpers]
  end
  subgraph host [LibreOffice host UNO]
    Export[Export selected graphic bytes]
    Apply[Insert text at cursor]
  end
  subgraph venv [User venv]
    Stub[Fixed RPC stub]
    Vision[vision.py dispatcher]
    Docling[vision_docling.py]
    Paddle[vision_paddle.py]
  end
  subgraph later [LLM access later]
    Tool[analyze_image tool]
    LLM[Multimodal LlmClient]
  end
  Settings --> RPS
  RPS --> Export --> Stub --> Vision
  Vision --> Docling
  Vision --> Paddle
  Docling --> Apply
  Paddle --> Apply
  Tool -.-> Export
  Tool -.-> Stub
  LLM -.-> Export
```

Trust model matches [embeddings](../embeddings.md) and [analysis](../calc/analysis-sub-agent.md): host UNO on main thread → fixed stub → `run_vision` → JSON → host applies to document.

---

## 9. Trusted helpers (planned API)

Future module: [`plugin/vision/venv/vision.py`](../../plugin/vision/venv/vision.py)

```python
HELPER_NAMES = frozenset({
    "extract_text",
    "extract_structure",
    "detect_objects",
    "detect_layout",
    "recognize_pipeline",
    "perceptual_hash",
})
```

| Helper | Stack | Vision Helpers picker |
|--------|-------|----------------------|
| `extract_text` | Docling (default) or PaddleOCR | **Phase 1** |
| `extract_structure` | Docling (default) or PaddleOCR PP-Structure | **Phase 3 — shipped** |
| `detect_objects` | Ultralytics | Phase 4 |
| `detect_layout` | Ultralytics + DocLayout | Phase 4 |
| `recognize_pipeline` | YOLO → PaddleOCR | Phase 4 |
| `perceptual_hash` | numpy | Phase 5 (optional) |

Template body (executable Python — host injects `image` from the selected graphic on Run):

```python
from writeragent.vision import run_vision

result = run_vision("extract_text", image)
```

With an empty `image_name` (default when calling with a string helper), Run exports the currently selected Writer or Calc embedded graphic as image bytes (see [§10 Error](#error)) into the sandbox variable `image` before execution. To override params or target a specific named graphic, pass a dictionary spec: `run_vision({"helper": "extract_text", "params": {"image_name": "Photo1"}}, image)`.

In the user venv, AliasImporter maps `writeragent.vision` to [`plugin/vision/__init__.py`](../../plugin/vision/__init__.py), which re-exports `run_vision` from [`plugin/vision/venv/vision.py`](../../plugin/vision/venv/vision.py). Calc and Writer `image_name` Run paths execute that import. Writer selection OCR does not; it calls [`plugin.scripting.client.run_vision`](../../plugin/scripting/client.py).

---

## 10. `extract_text` result JSON (normative)

Implementers and tests **must** match this contract. [`is_vision_result()`](../../plugin/vision/vision_egress.py) mirrors [`is_analysis_result`](../../plugin/calc/analysis_egress.py):

```python
def is_vision_result(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if "status" not in value:
        return False
    helper = value.get("helper")
    if isinstance(helper, str) and helper in HELPER_NAMES:
        return True
    if value.get("status") == "error":
        return "VISION" in str(value.get("code") or "")
    return False
```

### Success

```json
{
  "status": "ok",
  "helper": "extract_text",
  "full_text": "line1\nline2",
  "html": "<p>line1</p><p>line2</p>",
  "regions": [
    {"box": [x, y, w, h], "text": "line1", "confidence": 0.98}
  ],
  "metrics": {"line_count": 2, "mean_confidence": 0.94},
  "warnings": []
}
```

| Field | Required | Notes |
|-------|----------|-------|
| `html` | **Yes** on success | **Document insert uses this** — Docling/Paddle HTML through **`prepare_html_for_lo_import`**: `css-inline` → heading/body/table/MathML augment → single-wrap StarWriter insert ([`vision_html_export.py`](../../plugin/vision/venv/vision_html_export.py)) |
| `full_text` | Yes (may be `""`) | Plain reading-order text for metrics / debugging; not inserted into documents |
| `regions` | Yes (may be `[]`) | `box`: `[x, y, w, h]` pixels of the exported image (the visible crop), origin top-left. OCR PNG/JPEG bytes are stamped 72 DPI so Docling's page is one point per pixel |
| `regions[].confidence` | Per line | Float 0–1 |
| `metrics.line_count` | Recommended | Lines in `full_text` |
| `metrics.mean_confidence` | Recommended | Mean of region confidences |
| `warnings` | Yes (may be `[]`) | e.g. empty OCR |

### HTML insert pipeline and expectations

1. Docling `export_to_html` (`formula_to_mathml=True`, or Paddle HTML builders) → **`css_inline.inline(...)`** (required).
2. **`augment_lo_heading_styles`** — merge `font-size` / `font-weight` onto `<h1>`–`<h6>` (Docling’s h2 CSS is color/margins only).
3. **`augment_lo_body_paragraph_styles`** — Arial + line-height on bare `<p>` tags.
4. **`convert_latex_delimiters_to_mathml`** — leftover `$$…$$` / `\[…\]` / `\(...\)` (and conservative `$…$`) → `<math display="block|inline">` via vendored `latex2mathml`, so Writer’s mixed HTML+math insert creates native editable Math objects. Currency like `$ 35,934` is left alone, and single `$…$` with a space just inside the dollars, or with an ASCII letter, digit, `_` or `{` right after the closing one, stays text (with the opening dollar escaped as `&#36;` when blocked by the trailing character so Writer’s import scan does not re-parse it). Conversion is skipped if `latex2mathml` is missing. When it is not already importable, the loader looks in `<extension root>/vendor` and `<extension root>/plugin/lib`. That root is three directories above `plugin/vision/venv/` (`venv → vision → plugin → root`), the same depth `ensure_plugin_on_path` uses for a file directly under `plugin/<pkg>/`.
5. **`promote_table_header_rows`** — first row that already has `<th>` is wrapped in `<thead>` (remaining rows `<tbody>`). Layout tables with `border:none` (two-column bbox HTML) are skipped. Section rows such as `ASSETS:` stay in the body.
6. **`augment_lo_table_styles`** — `border="1"` plus `border-collapse` / `1px solid #ccc` on data tables and cells; `<th>` gets `background-color: #f0f0f0; font-weight: bold`. StarWriter often drops stylesheet table rules; the HTML attribute plus inline CSS keep gridlines.
7. Host [`insert_vision_result`](../../plugin/vision/vision_egress.py) → [`prepare_vision_writer_insert`](../../plugin/vision/vision_egress.py) (paragraph after graphic + collapse UI caret) → [`insert_html_at_cursor`](../../plugin/writer/html_insert.py) (StarWriter filter; full documents are stripped to body markup before wrap).

**What you should see:** section headings **bold and larger** than body paragraphs; **visible table gridlines** and distinct header rows (`<thead>` / shaded `<th>`, which LibreOffice can repeat on each page); LaTeX formulas as **editable LibreOffice Math** objects when Docling emitted TeX or MathML. **Not expected:** flyer colors, multi-column layout, or panel backgrounds (Docling does not export that visual design). For a **future dev plan** to improve visual fidelity, see [§21 Visual/layout HTML fidelity (partly shipped)](#21-visuallayout-html-fidelity-partly-shipped).

**Troubleshooting (Writer):** grep `writeragent_debug.log` for `insert_vision_result:` — a successful run logs `helper`, `html_len`, `h_tags`, and `style_attrs`. Missing line → old extension or insert path not reached; `h_tags=0` → upstream HTML has no headings. If the **image disappears** after insert, redeploy the extension (older builds imported HTML at the graphic anchor and replaced the selection). Current builds insert a paragraph break after the anchor first; a regression surfaces as `The image was removed during OCR insert.`

### Error

Host multi-image OCR (`run_and_insert_vision_for_selection`) records per-image/insert `ToolExecutionError` and OCR error results in `failures` and keeps going: images after the failure are still OCR'd and inserted, and the run then returns `status: error` built from the first failure. A worker-level `ToolExecutionError` (`"worker" in exc.details`, such as `VENV_TIMEOUT` or `IPC` failure) or an unexpected per-image exception stops the loop (or raises if no image completed) so finished images stay reported; if `cancel` is set when a worker error arrives, it returns the stopped result without recording a failure. Earlier images stay inserted. The error dict also has `partial` (true when at least one image succeeded), `inserted`, `images_processed`, `image_names` (successes only), `failed_image`, `failed_images`, and `individual_results`. `deleted_images` and `kept_images_delete_not_trackable` (names) are on ok, error, and stopped results, only when at least one image was deleted or kept because the delete could not be tracked. The LLM tool copies `partial`, `images_processed`, `image_names`, `failed_image`, `failed_images`, `inserted`, `deleted_images`, and `kept_images_delete_not_trackable` (when present) into `details`. When an earlier image's Writer insert was recorded as a tracked change, the error and cancelled (`USER_STOPPED`) results carry `recorded: true`; the tool removes it from `vision_result` and calls `flag_tracked`, so the error has top-level `tracked: true` and `pending_review: true` (plus `review_mode` in Record/Wait) and the do-not-resolve note in `message`. A document closed during selection discovery, while a named image is looked up, or while any image is exported (including kept Calc, Draw, and Impress shapes) ends the run with `DocumentDisposedError`, in the batch and in Preview, and returns no partial result.

Host `run_trusted_vision` rejects a helper outside `HELPER_NAMES` with `VISION_ERROR` before export. `resolve_vision_image` passes through an uncropped, unflipped native JPEG's original encoded bytes with its APP1 (EXIF, XMP) and APP2 (multi-picture index, ICC) metadata segments removed when the stream fits within `VISION_IMAGE_MAX_BYTES` (15 MiB, under the 16 MiB pickle frame cap). A cropped, unflipped native JPEG whose visible crop is baked is stored as JPEG (quality 85) instead of PNG. Other formats (including PNG, to avoid APNG and 16-bit greyscale failures), flipped pictures, unbaked cropped JPEGs (a Calc, Draw or Impress picture whose file has no physical size, or a region too large to bake), oversized originals, JPEGs with one zero JFIF density value (which LibreOffice ignores but Docling rejects), and JPEGs whose marker walk fails fall through to the export path: bake the visible crop when possible, store as PNG, retry once as JPEG (quality 85) when PNG exceeds `VISION_IMAGE_MAX_BYTES`, and return `IMAGE_TOO_LARGE` without sending if it is still over the limit. After that export, PNG `pHYs` and JPEG JFIF density are set to 72 DPI (`neutral_ocr_image_bytes`) so Docling's image page is one point per pixel; the Docling worker stamps the same 72 DPI on image bytes it did not get from that export. Both engines enable `ImageFile.LOAD_TRUNCATED_IMAGES` when decoding so truncated JPEGs LibreOffice still displays remain readable. PDF bytes do not fall back to Paddle.

Calc insert uses the shape kept at discovery when discovery found one, else `image_name`. An unknown name is `IMAGE_NOT_FOUND`, not a write under the current selection.

```json
{
  "status": "error",
  "code": "PADDLEOCR_UNAVAILABLE",
  "helper": "extract_text",
  "message": "Install paddleocr and paddlepaddle in your venv (Settings → Python)."
}
```

| `code` | When |
|--------|------|
| `NO_IMAGE_SELECTED` | Host: no image in the selection, or the selected image has no image data |
| `IMAGE_NOT_FOUND` | Host: `image_name` not found via `get_graphic_object_by_name`, or the named image has no image data |
| `IMAGE_EXPORT_FAILED` | Host: LibreOffice could not crop or export the image |
| `IMAGE_TOO_LARGE` | The final exported bytes (the JPEG fallback after an oversized PNG, or the direct JPEG of a cropped JPEG) exceed `VISION_IMAGE_MAX_BYTES` (after any oversized original bytes fell through) |
| `DOCUMENT_DISPOSED` | Host: the document closed during discovery, a named lookup, export or insert (raised as `DocumentDisposedError`; `execute_safe` reports this code for the LLM tool) |
| `NO_OUTPUT_ANCHOR` | Calc: selected graphic has no resolvable cell **Anchor** |
| `INVALID_PARAM` | Worker: a setting Docling rejects (its `ValueError`s, an unsupported `rapidocr_model_size` for the language); no Paddle fallback. An unknown `engine` is normally rejected on the host as `VISION_ERROR` |
| `PADDLEOCR_UNAVAILABLE` | Import/install failure in venv (paddle engine or fallback) |
| `DOCLING_UNAVAILABLE` | Docling not installed (`engine=docling`, no fallback) |
| `DOCLING_API_MISMATCH` | Installed Docling older than 2.145; message names the version and the upgrade command (Paddle fallback applies) |
| `CSS_INLINE_UNAVAILABLE` | `css-inline` not installed — required for pretty HTML insert: `pip install css-inline` |
| `OCR_BACKEND_UNAVAILABLE` | Chosen engine's packages/program missing or wrong platform (message carries the install line), or an installed engine cannot import/start (broken RapidOCR/ONNX/OpenVINO/Paddle/torch/EasyOCR/ocrmac/Nemotron dependency, Tesseract program does not run, Apple Vision lists no languages); no Paddle fallback |
| `OCR_MODELS_MISSING` | Docling OCR/layout/table model files are missing, a first-use RapidOCR model download failed (`DownloadFileException`), or `vision.artifacts_path` is not a folder (`docling-tools models download` or clear `artifacts_path`); no Paddle fallback (Paddle model download failures stay `VISION_ERROR`) |
| `OCR_LANGUAGE_UNSUPPORTED` | Docling's OCR engine or PaddleOCR has no model for the requested language (`details` has `language`, `engine`) |
| `VISION_ERROR` | OCR runtime failure, or a helper name the host rejects |
| `UNKNOWN_HELPER` | Worker: helper not in `HELPER_NAMES` (`vision_common.py`) |

---

## 10b. `extract_structure` result JSON (normative)

Same [`is_vision_result()`](../../plugin/vision/vision_egress.py) guard as [§10](#10-extract_text-result-json-normative).

### Success

```json
{
  "status": "ok",
  "helper": "extract_structure",
  "full_text": "Title\nItem\tQty",
  "html": "<h2>Title</h2><table>...</table>",
  "blocks": [
    {"type": "text", "text": "Title", "box": [x, y, w, h]},
    {"type": "table", "text": "", "box": [x, y, w, h]}
  ],
  "tables": [
    {"name": "table_1", "columns": ["Item", "Qty"], "rows": [["Widget", "2"]], "truncated": false, "total_rows": 1}
  ],
  "metrics": {"block_count": 2, "table_count": 1},
  "warnings": []
}
```

| Field | Required | Notes |
|-------|----------|-------|
| `html` | **Yes** on success | **Document insert uses this** (structure + tables as HTML) |
| `full_text` | Yes (may be `""`) | Plain reading-order text; not inserted into documents |
| `blocks` | Yes (may be `[]`) | Layout regions from PP-Structure. A `table` block is not also written as a paragraph: PP-Structure’s `html` field is the table grid (`tables[]` / one `<table>`), not escaped `&lt;table&gt;` text beside it. PaddleOCR 3.x reads that grid from `table_res_list[].pred_html` and prose from `parsing_res_list` (`block_label` / `block_content` / `block_bbox`); 2.x `{type, bbox, res}` regions still parse |
| `tables` | Yes (may be `[]`) | Structured table dicts (also reflected in `html`; a truncated Paddle table's HTML is followed by the `(showing first rows; N total)` note). Each table may include `spans`: `{row, col, rowspan, colspan}` 0-based in the header+body grid (text only in the origin cell — do not repeat spanned labels). Docling cells and Paddle PP-Structure HTML colspan/rowspan both go through `table_from_span_cells`, which keeps header row 0 plus up to `MAX_TABLE_ROWS` (200) body rows (`total_rows`, `truncated`, `hint` when exceeded); Paddle HTML columns remain capped at 200 |
| `metrics.block_count` | Recommended | Length of `blocks` |
| `metrics.table_count` | Recommended | Length of `tables` |
| `warnings` | Yes (may be `[]`) | e.g. `"No structure detected."` |

Empty `html` after a successful OCR run is treated as an error at insert time (`VISION_ERROR`).

### Error

Same error envelope as [§10](#10-extract_text-result-json-normative); `helper` is `extract_structure`. PP-Structure import failures use `PADDLEOCR_UNAVAILABLE`.

---

## 11. Selection and error UX

User-visible strings (gettext-ready). Host may raise [`ToolExecutionError`](../../plugin/framework/errors.py) with `details["code"]` before venv call.

| Condition | Behavior |
|-----------|----------|
| No document | Same as Run Python Script today |
| Not Writer/Calc | Vision Helpers **hidden** in picker; fast path returns error if header run anyway |
| No graphic in selection / export fails | `NO_IMAGE_SELECTED` — *Select an embedded image (or a range containing images), then Run again.* (Writer) or *Select an embedded image, then Run again.* (Calc/Draw/Impress/other) |
| Writer selection spans multiple images | OCR each graphic separately; insert HTML after **each**; intervening text ignored; selection collapsed before insert |
| `image_name` set but not in document | `IMAGE_NOT_FOUND` — *Image '{name}' not found. Use image_list or leave image_name empty and select the graphic.* |
| Calc graphic not cell-anchored (or kept image deleted before insert) | `NO_OUTPUT_ANCHOR` — *Anchor the image to a cell, select it, then Run again.* |
| Venv missing or old Docling / missing Paddle | `DOCLING_UNAVAILABLE`, `DOCLING_API_MISMATCH` (Docling too old), or `PADDLEOCR_UNAVAILABLE` — pip install + Settings → Python path |
| OCR returns empty | `status: ok`, `full_text: ""`, `html: ""`, `warnings: ["No text detected."]` — nothing is inserted; dialog/tool report no text |
| Success (Writer/Calc) | Insert **`html`** after each Writer graphic or cell below Calc anchor; status — *Inserted formatted HTML* |
| HTML looks like plain body text | Check log for `insert_vision_result:`; redeploy extension; confirm `css-inline` in venv. Headings need post-inline augment (see [§10 HTML pipeline](#html-insert-pipeline-and-expectations)) |
| Success (Calc) | Multi-cell report below anchor; status — *Wrote N rows* |
| Timeout | Docling's budget is 300 s, or `document_timeout` + 60 s when that is larger (capped at 600); Paddle uses 120 s. User `python_exec_timeout` unchanged. See [`run_vision`](../../plugin/scripting/client.py) / §2.5. |
| Insert fails with “no text selection” while image is selected | Rare with current builds; report if `prepare_vision_writer_insert` raises before insert. |
| OCR text inserted but image vanished | StarWriter HTML import at the graphic anchor can replace the image. Fixed: model-level paragraph break after the anchor, then collapse the view cursor before `insert_html_at_cursor`. |
| Range selection deleted intervening text | Insert must not run while a multi-character selection is active. Fixed: discover graphic names first, collapse selection, insert by name after each graphic. |

**UX note:** Select an **embedded image**, multi-select graphics, or a **range containing images**, then Run. Writer inserts OCR output immediately **after each** graphic.

---

## 12. IPC and worker payload

- Host packs `image` as **`bytes`** in worker `data=` alongside `spec` and `context` — see [§4.4](#44-host-image-wire-format).
- Reuse [`run_code_in_user_venv`](../../plugin/scripting/venv_worker.py) Pickle5 path in its own process (see Dedicated vision subprocess below).
- No new protocol for MVP.
- Return **JSON-serializable dict only** — not raw `ndarray`.

### Dedicated vision subprocess

OCR uses **`WORKER_POOL_VISION`** — a warm venv child isolated from Calc `=PY()` cells and chat scripts, the same pattern as [`WORKER_POOL_EMBEDDINGS`](../embeddings.md#dedicated-embeddings-subprocess). Long OCR runs do not block formula cells, and stopping, timing out, or crashing OCR does not clear variables in any open workbook.

| Pool | Use |
|------|-----|
| `WORKER_POOL_DEFAULT` | Calc `=PY()`, chat `python_run_script` |
| `WORKER_POOL_VISION` | host `run_vision` (Preview, Run, Run Python Script vision scripts, chat `image_extract_structure`) |

Same `scripting.python_venv_path`. A chat `python_run_script` script that imports and calls `run_vision` itself runs it in the script's process. The `"Shared Python process restarted (all workbooks)."` hint is appended only when `WORKER_POOL_DEFAULT` restarts.

---

## 13. Install, models, and self-check

Venv package requirements for Vision Helpers are also summarized in the [domain package groups table](../scripting/numpy-domains.md#planned-domain-package-groups). Trusted-code pattern (host stub → venv module): [../enabling_numpy_in_libreoffice.md §5](../enabling_numpy_in_libreoffice.md#trusted-extension-code-in-the-venv).

```bash
pip install "docling>=2.145" onnxruntime css-inline
```

**RapidOCR notes:** Docling uses PP-OCRv6 models for about 52 languages (where `rapidocr_model_size` applies); for other languages it selects PP-OCRv5 (`onnxruntime`, `openvino`, `paddle`) or PP-OCRv4 (`torch`), logs a warning, and ignores `rapidocr_model_size`. For CUDA, install `onnxruntime-gpu` instead of `onnxruntime` (never both), and `paddlepaddle-gpu` for `rapidocr_paddle`. On Windows, `device=auto` requests DirectML; `num_threads` is forwarded to `onnxruntime`, `openvino`, and `paddle`. `rapidocr` 3.9.2 depends on `opencv-python`. For offline use, prefetch models with:

```bash
docling-tools models download rapidocr --rapidocr-backend-lang onnxruntime:iso:en [--rapidocr-model-size medium] -o <artifacts_path>
```

**First run:** Uses the single long trusted budget (vision resolver chooses appropriate value for engine + optional hidden `vision.worker_timeout_sec` override). Does not use the user `scripting.python_exec_timeout`.

**Self-check (shipped):** [`run_venv_self_check_with_progress`](../../plugin/scripting/venv_diagnostics.py) merges a **host subprocess** probe for vision packages (not the sandboxed warm-worker diagnostic — `docling`/`paddleocr` are not blocked but not part of curated extras, and probed via host subprocess per §15):

| Probe | Report |
|-------|--------|
| `import docling.document_converter`, `OCR_BACKENDS` engine modules (`rapidocr`, `onnxruntime`, `openvino`, `paddle`, `torch`, `easyocr`, `nemotron_ocr`, `ocrmac.ocrmac`), `css_inline`, `tesseract` (`--version` / `--list-langs`) | OCR required: Docling ≥ 2.145, the configured `vision.ocr_backend` engine's packages/program, and `css_inline`; Missing (OCR) when stack not ready (other engines are never counted as Missing). A present `nemotron_ocr` also runs Docling's `NemotronOcrModel.validate_runtime` with Docling's default `AcceleratorOptions()` and imports `CHECKPOINT_FILES` and `NemotronOCRV2`. Prints `OCR engine: <id>` (unless ready with Paddle), Docling version, Tesseract version/languages, and reason lines for any installed package that fails to import (including an old Docling) |
| `import paddleocr`, `import paddle` | optional fallback (or OCR ready when Paddle-only); never required Missing when Docling works |
| `import ultralytics` | Optional (not installed) until Phase 4 |
| Optional `import skimage` | Optional (not installed) |

Docling without rapidocr and onnxruntime is not OCR-ready. The default backend is rapidocr (vision_common.DEFAULT_OCR_BACKEND).

When any group still has Missing packages, Test ends (after all probes finish) with copy-paste lines:

```text
To install remaining packages:
uv pip install …
pip install …
```

Tied to **Settings → Python → Test** only.

---

## 14. Caching

Optional per-folder cache beside embeddings ([`../embeddings.md`](../embeddings.md)) — OCR JSON keyed by content hash. **Not required for Phase 1.**

---

## 15. Security and sandbox

| Code path | Sandbox |
|-----------|---------|
| **Vision Helpers fast path** | Trusted `vision.py` only — same as analysis helpers |
| LLM `python_run_script` | AST blocklist/extras — optional later |
| Subprocess | Always the real isolation boundary |

`writeragent.vision` is on `PUBLIC_PLUGIN_IMPORTS` and `plugin.vision.venv.*` stays blocked; **do not** add `docling` or `paddleocr` to LLM sandbox extras — they stay inside trusted modules only.

---

## 16. Implementation phases

Phases prioritize **user exposition**; LLM integration is last.

| Phase | Deliverable | User-visible? |
|-------|-------------|---------------|
| **0** | Design doc + cross-links | — |
| **1** | Writer-only: Vision Helpers `[Vision] extract_text` + fast path + Writer insert + tests | **Yes — shipped** |
| **1b** | **Calc:** Vision Helpers + sheet egress (`vision_egress.py`) | **Yes — shipped** |
| **1b.2** | Draw/Impress text-box egress | **Yes** (planned) |
| **2** | Settings **Test** reports paddle/ultralytics; install messaging; dedicated vision worker timeout | **Yes — shipped** |
| **3** | `extract_structure`; export by graphic name (`image_name` param) | **Yes — shipped** |
| **4** | `detect_objects`, `recognize_pipeline`, Ultralytics helpers + templates | **Yes** |
| **4v** | **Visual/layout HTML** — colored panels, columns, bbox-driven layout HTML (see [§21](#21-visuallayout-html-fidelity-partly-shipped)) | **Yes** (planned) |
| **5** | Per-folder vision cache; `perceptual_hash`; optional context menu | Partial |
| **6** | **`image_extract_structure`** via `domain=vision` (gated on venv); **`analyze_image`** multi-helper; optional multimodal hybrid | **Partial — shipped** (`extract_structure` only) |

**Explicitly not before Phase 6 remainder:** full `analyze_image` helper surface, sidebar multimodal image payloads.

---

## 17. Phase 1 acceptance criteria

Checklist for implementers / QA:

- [x] `make test` passes with mocked Paddle (no real models in CI)
- [x] Writer document open → script picker shows **Vision Helpers → [Vision] extract_text**
- [x] Calc document open → **no** Vision Helpers section (Phase 1)
- [x] Graphic selected + Run → **formatted HTML inserted** at text cursor (manual QA with real Docling/Paddle venv)
- [x] No graphic / export fails → `NO_IMAGE_SELECTED` message
- [x] Missing paddle in venv → `PADDLEOCR_UNAVAILABLE` with Settings hint (venv helper returns error JSON)
- [x] Monaco: Attach disabled for vision built-ins (`origin === "vision"`)
- [x] No `analyze_image` tool or chat registration

---

## 17b. Phase 1b Calc acceptance criteria

- [x] `make test` passes with mocked Paddle (no real models in CI)
- [x] Calc document open → script picker shows **Vision Helpers → [Vision] extract_text**
- [x] Writer behavior unchanged (regression)
- [x] Draw/Impress → **no** Vision Helpers section (until Phase 1b.2)
- [x] Calc: cell-anchored graphic selected + Run → OCR report below anchor cell
- [x] Calc: no graphic / export fails → `NO_IMAGE_SELECTED`
- [x] Calc: graphic without cell anchor → `NO_OUTPUT_ANCHOR`
- [x] Missing paddle in venv → `PADDLEOCR_UNAVAILABLE` (unchanged)
- [x] No `analyze_image` tool registration

---

## 17c. Phase 2 acceptance criteria

- [x] `make test` passes (mocked self-check formatting; no real paddle in CI)
- [x] Settings → Python → **Test** shows **Vision Libraries** with OCR ready / Optional for `paddleocr`, `paddle`, `ultralytics`, `skimage` (not required Missing when Docling works)
- [x] When required packages are Missing (any group), Test appends `uv pip install …` then `pip install …` at the bottom
- [x] When `paddleocr`/`paddle`/`ultralytics`/`skimage` are absent but OCR is ready, they appear under Optional (not installed), not in the required install footer
- [x] Vision RPC uses `DOCLING_WORKER_TIMEOUT_SEC` (docling default) or `VISION_WORKER_TIMEOUT_SEC` (`engine=paddle`), not `scripting.python_exec_timeout`
- [x] `PADDLEOCR_UNAVAILABLE` includes concrete pip install command

---

## 17e. Phase 3 acceptance criteria

- [x] `make test` passes with mocked Paddle and mocked PPStructureV3 (no real models in CI)
- [x] Script picker shows **Vision Helpers → [Vision] extract_structure** (Writer + Calc)
- [x] `params.image_name` empty → exports selected graphic; non-empty → resolves via `image_list` names
- [x] Unknown `image_name` → `IMAGE_NOT_FOUND` before venv call
- [x] `extract_structure` Writer: structure text inserted at cursor
- [x] `extract_structure` Calc: tables written as multi-cell report below graphic anchor
- [x] No `analyze_image` tool registration

---

## 18. LLM access

**Phase 6 partial (shipped):** local OCR in chat via specialized domain **`vision`** — same `run_trusted_vision` / `extract_structure` stack as manual Vision Helpers. LLM/MCP expose only **`image_extract_structure`** (text and structure). The `extract_text` venv helper remains for Run Python Script / fallback.

### 18.1 Shipped: `image_extract_structure`

| Piece | Location |
|-------|----------|
| Tool | [`ExtractStructureFromImage`](../../plugin/vision/vision_tools.py) — `image_extract_structure` |
| Domain | `delegate_to_subagent` with `domain="vision"` — **gateway shortcut** (runs OCR directly, no Smol sub-agent; same pattern as `web_research`; always inserts into document) |
| Backend | [`run_trusted_vision`](../../plugin/vision/vision_runner.py) → [`run_vision`](../../plugin/scripting/client.py) |
| Insert | [`insert_vision_result`](../../plugin/vision/vision_egress.py) when `insert_into_document=true` (default) |
| Gating | [`vision_venv_configured`](../../plugin/vision/vision_availability.py) — schema/prompt gate: Settings venv path + resolvable `python` only (no import probe on Send). Package presence is validated at OCR runtime and in Settings → Python → Test (which runs [`probe_vision_packages`](../../plugin/scripting/venv_diagnostics.py)); domain/tool hidden when venv is not configured |

| Argument | Role |
|----------|------|
| `image_name` | Optional graphic name (`image_list`); empty = **selected graphic** |
| `insert_into_document` | Default `true` — insert HTML at Writer cursor or Calc cell below anchor |
| `params` | Optional vision overrides (`engine`, `ocr_backend`, …) merged with `vision.*` settings |

**Prompt rule:** You must use `domain=vision` delegation (empty `task`) to perform OCR when the venv stack is available — extracts text and structure from the selected graphic and inserts a high-quality representation into the document (no nested sub-agent). Writer, Calc, and Draw: `vision` catalog line in the specialized domain list (only when vision is available). When Writer records the insert (in Record/Wait, or while the user has Track Changes > Record on), the result carries `tracked: true`, `pending_review: true`, and (in Record/Wait) `review_mode` plus the pending-review note in `message`.

**Multimodal chat models:** Native vision APIs do not receive embedded doc images today — local `vision` remains authoritative for OCR + document insert. Optional future: attach exported graphic bytes to chat for semantic Q&A ([§18.2](#182-multimodal-llm-vision-optional-after-tool)).

### 18.2 Planned: `analyze_image` (multi-helper)

| Argument | Role |
|----------|------|
| `helper` | One of `HELPER_NAMES` |
| `params` | Helper-specific (`roi`, …) |
| `source` | `selection` \| graphic from `image_list` \| path from `image_list_nearby_files` |

Host: resolve `source` → bytes → `run_vision` → apply via **same egress** as manual path ([§2.4](#24-applying-results-host-egress)).

### 18.3 Multimodal LLM vision (optional, after tool)

For semantics (“explain this diagram”), not raw OCR — hybrid with local OCR first. Chat today sends text `[DOCUMENT CONTENT]` only; see [generation.md](generation.md) for remote **generation**.

---

## 19. Out of scope

- LLM/chat as the **only** path to OCR (manual Vision Helpers come first)
- Phase 1 Calc/Draw egress (deferred to **Phase 1b**)
- Shipping Paddle/YOLO weights in the OXT
- Real-time video
- Making `image_list_nearby_files` readable via `document_research`
- Replacing LO-DOM / Draw semantic tree with screenshots for vector slides
- README user-facing promises before Phase 1 ships

---

## 20. Suggested agent prompt

Copy when handing work to an coding agent:

> Implement **Phase 1 only** per [recognition.md §4 Phase 1 development plan](recognition.md#4-phase-1-development-plan-agent-handoff) and [§17 acceptance criteria](recognition.md#17-phase-1-acceptance-criteria). Mirror the analysis helpers stack (`analysis_templates`, `document_scripts`, `client.py`, `analysis_runner`, `python_runner` fast path, `analysis_egress`). **Writer only.** Export selected graphic to PNG bytes, run `extract_text` via trusted `vision.py`, insert **`html` at the text cursor**. Mock PaddleOCR in tests. **Do not** register chat tools, `analyze_image`, or Calc/Draw egress.

---

## 21. Visual/layout HTML fidelity (partly shipped)

**Status:** **Phase 1 text/HTML pipeline** (css-inline, heading/body augment, single-wrap StarWriter insert) is shipped; Docling HTML is always inserted in both Writer and Calc. Tier B (block color sampling), Tier A semantic enrichment, and Phase 4 host insert remain open; this section describes the full plan to make results look **closer to marketing flyers, posters, and multi-column infographics** (e.g. the Akihabara weekend guide in [`Showcase/HermesAkihabara.png`](../Showcase/HermesAkihabara.png)).

**Goal:** Preserve **reading order and semantics** while recovering **approximate** layout: colored header bands, side-by-side columns, tinted panels, and per-block text/background colors sampled from the source image. **Not** pixel-perfect reproduction and **not** re-inserting the source PNG (user already has the graphic selected).

**Non-goals:** PDF-level fidelity, arbitrary CSS (flexbox/grid as authored in browsers), embedded web fonts from the image, or replacing Docling with a remote vision LLM for layout.

### 21.1 Why structured text is not enough today

| Layer | Limit |
|-------|--------|
| **Docling `export_to_html`** | Semantic tree → HTML with a generic Docling stylesheet. Section labels become `<h2>`; body lines become plain `<p>`. **No** panel backgrounds, **no** column grid, **no** per-line colors from the raster. |
| **css-inline + augment** ([`vision_html_export.py`](../../plugin/vision/venv/vision_html_export.py)) | Fixes LO’s dropped `<style>` blocks; adds bold/size on headings, Arial on bare `<p>`, table gridlines/`<thead>`, and TeX→MathML. Still **monochrome flow** in one column. |
| **HTML (StarWriter) import** ([`html_import.py`](../../plugin/writer/html_import.py)) | Inline `style=` on tags survives for **font-weight**, **font-size**, **color**, and **background-color** on simple blocks — but **not** reliable CSS grid/flex, and nested `<div>` layout often collapses to stacked paragraphs. |
| **Akihabara fixture** | Docling yields **9× `<h2>`, 7× `<p>`, 0 tables** — layout information exists in **block bboxes** in the Docling model, not in exported HTML. |

So “look better” requires **generating HTML Docling does not export**, or **post-processing the Docling document model + source PNG** before insert.

### 21.2 Target fidelity tiers (pick per release)

Implement in order; each tier is independently shippable behind a template param.

| Tier | User-visible result | Complexity | Depends on |
|------|---------------------|------------|------------|
| **A — Stronger semantic HTML** | Heading levels, `<strong>` inside titles, table borders when Docling finds tables, optional bullet lists from list items | Low | Docling labels only |
| **B — Block colors** | Header lines with **background-color** + **color** sampled from bbox; body in default panel | Medium | PNG + Docling bboxes |
| **C — Multi-column flow** | Left/right columns approximated with **HTML table grid** or aligned `<td>` cells (LO-safe) | Medium–high | Column clustering on bboxes |
| **D — Spatial layout HTML** | Absolute-ish positioning via **nested tables** or **Writer frames** (host UNO) for non-linear flyers | High | Host egress + layout engine |

**Recommendation:** Ship **B** first (biggest visual win on flyers for modest code), then **C**, defer **D** unless table-grid is insufficient.

### 21.3 Architecture (proposed)

```mermaid
flowchart TD
  subgraph venv [Vision venv]
    Docling[Docling convert]
    Export[export_to_html OR layout builder]
    Sample[PIL/numpy color sample per bbox]
    Layout[Future layout HTML module]
    Inline[css-inline + augment]
  end
  subgraph host [LibreOffice host]
    Egress[insert_vision_result]
    SW[HTML StarWriter OR XHTML spike]
  end
  PNG[Selected graphic PNG] --> Docling
  PNG --> Sample
  Docling --> Layout
  Sample --> Layout
  Layout --> Inline
  Export --> Inline
  Inline --> Egress --> SW
```

**Module:** [`plugin/vision/venv/vision_html_export.py`](../../plugin/vision/venv/vision_html_export.py) (pure Python in venv — no UNO).

**Proposed Tier B contract (not yet implemented):**
- Input: `DoclingDocument`, source `png_bytes`, `params` (`html_mode`, `color_samples`, `column_gap_px`, …).
- Output: single HTML string (same contract as today’s `result["html"]`).

**Proposed Tier B mode switch (`params.html_mode`, not yet implemented):**

| `params.html_mode` | Behavior |
|--------------------|----------|
| `structured` (default) | Docling `export_to_html` path (not what runs today; see [§21.6](#216-phase-2--column-detection-tier-c-shipped)) |
| `layout` | Walk Docling blocks + sample colors → layout HTML → `prepare_html_for_lo_import` |
| `structured+layout` (optional) | Docling HTML body embedded inside layout shell for hybrid |

Wire through [`vision_templates.py`](../../plugin/vision/vision_templates.py) defaults and `[Vision] extract_text` script header params (same pattern as `engine`, `ocr_backend`).

### 21.4 Phase 0 — Validation spikes (1 day, low risk)

Do these **before** building layout HTML to avoid dead ends.

| Spike | Question | How | Pass criteria |
|-------|----------|-----|---------------|
| **0a — StarWriter colors** | Does LO keep `background-color` / `color` on `<h2>` and `<td>`? | UNO test: insert fixture with `style="background-color:#c00;color:#fff"` | CharColor + paragraph/cell background visible in Writer |
| **0b — XHTML import** | Is **XHTML Writer File** better than StarWriter for vision HTML? | Temporarily call `insertDocumentFromURL` with `XHTML_FILTER` on same fixture; compare | Documented go/no-go in this section; only switch if clearly better |
| **0c — Table grid** | Can a 2-column flyer be approximated with `<table><tr><td>…</td><td>…</td></tr></table>`? | Hand-authored HTML → UNO insert on Akihabara-like content | Two columns readable; acceptable wrap on narrow page |
| **0d — Docling block walk** | What labels/bboxes exist on Akihabara? | One-off script: dump `document.iterate_items()` / structure map | JSON fixture checked into `tests/fixtures/vision/akihabara_blocks.json` |

**Files:** extend [`tests/writer/test_format_uno.py`](../../tests/writer/test_format_uno.py); optional `tests/fixtures/vision/`.

### 21.5 Phase 1 — Block color sampling (Tier B)

**Objective:** Red banner, gray subheads, and white-on-color titles **approximately** match the image.

1. **Collect blocks** from Docling after `_convert_image_bytes(...)`:
   - Reuse [`_map_docling_document`](../../plugin/vision/venv/vision_docling.py) / provenance [`prov_bbox_to_xywh`](../../plugin/vision/venv/vision_docling.py).
   - Map `label` → HTML tag (`section_header` → `h2`, `text` → `p`, `list_item` → `li`, …).

2. **Sample colors** per block bbox from PNG (Pillow already in vision stack):
   - Crop bbox (clamp to image bounds).
   - **Background:** median or dominant color of outer 20% ring (avoids text pixels).
   - **Foreground:** median of high-contrast pixels or OCR mask if available; fallback `#ffffff` / `#000000` by luminance.
   - Cap saturation extremes for readability (optional WCAG-ish contrast check).

3. **Emit HTML** with inline styles only:
   ```html
   <h2 style="background-color:#b91c1c;color:#ffffff;font-size:14pt;font-weight:bold;padding:6px 8px;">AKIHABARA: …</h2>
   <p style="font-family:Arial,sans-serif;color:#333;background-color:#f5f5f5;padding:4px;">Body…</p>
   ```

4. **Pipeline:** `layout_html_from_docling(document, png_bytes, params)` → `prepare_html_for_lo_import()` (css-inline still runs; augment merges with sampled styles).

5. **Tests:**
   - Unit: mock PNG array + fixed bboxes → assert `background-color` in output (no Docling in pytest).
   - Golden: hash-stable HTML subset for Akihabara fixture (optional `--run-slow` with real Docling).
   - UNO: insert colored header fixture → assert `CharColor` / cell or paragraph fill where LO exposes it.

**Estimated effort:** 2–3 days including tests and manual QA on Akihabara + one table-heavy scan.

### 21.6 Phase 2 — Column detection (removed)

The earlier two-column band layout experiment was removed because Docling HTML preserves reading order and table placement better.

### 21.7 Phase 3 — Tier A semantic enrichment (can parallel Phase 1)

Low-cost improvements without layout engine:

| Enhancement | Source | HTML |
|-------------|--------|------|
| List detection | Docling `list_item` labels | `<ul><li>…</li></ul>` |
| Table markup | Docling tables (already in `extract_structure`) | reuse `_html_table_from_columns_rows` in [`vision_html_export.py`](../../plugin/vision/venv/vision_html_export.py) |
| Title vs section | Docling `title` vs `section_header` | `h1` vs `h2` mapping in augment table |
| Bold spans | RapidOCR word boxes with high confidence caps | optional `<strong>` on ALL-CAPS lines |

Wire **`extract_text`** to optionally call the same table export path when `for_structure=True` finds tables (today Akihabara has none).

**Estimated effort:** 1 day.

### 21.8 Phase 4 — Host / insert path (if Tiers B–C insufficient)

Only if inline HTML + tables still collapse in Writer:

| Option | Pros | Cons |
|--------|------|------|
| **`data-lo-style` + post-apply** ([`html_import_styles.py`](../../plugin/writer/html_import_styles.py) `apply_block_lo_styles`) | Native Heading 1/2 styles | Today `insert_content_at_position` uses `apply_styles=False` beside selection to avoid corrupting neighbor paragraphs — needs **vision-only** insert helper |
| **XHTML import path** | Preserves class/style model on read path | Write path untested for vision; spike 0b |
| **Writer text frames** ([`plugin/writer/specialized/textframes.py`](../../plugin/writer/specialized/textframes.py) patterns) | True positioned columns | Heavy UNO; Calc egress differs; Draw/Impress separate |
| **Insert as ODT fragment** | Full layout control | Largest scope; new filter/temp-doc dance |

**Recommendation:** Try **inline table-grid + colors** first; only add host complexity if UNO tests fail.

### 21.9 Template, settings, and UX

| Surface | Change |
|---------|--------|
| [`vision_templates.py`](../../plugin/vision/vision_templates.py) | Document `html_mode`, `column_mode`; default stays `structured` |
| Built-in `[Vision] extract_text` script | Optional second template `[Vision] extract_text (layout)` with `html_mode=layout` |
| Settings → Python | No new required packages for Tier B/C (Pillow/numpy already assumed) |
| Status string ([`python_runner.py`](../../plugin/scripting/python_runner.py)) | *Inserted layout HTML (N columns, M colored blocks)* |
| Docs | Update [§10 HTML pipeline](#html-insert-pipeline-and-expectations) when shipped |

### 21.10 Testing strategy (full phase)

| Layer | Tests |
|-------|--------|
| Color sampling | Future layout HTML unit tests — pure functions, synthetic 10×10 PNG arrays |
| Layout clustering | Fixed bbox fixtures → column assignment |
| Integration | Mock Docling document + PNG bytes → `run_vision` → `html` field shape |
| UNO | [`test_format_uno.py`](../../tests/writer/test_format_uno.py) — colored header, two-column table |
| Regression | Existing [`test_vision_html_export.py`](../../tests/vision/venv/test_vision_html_export.py) — `html_mode=structured` unchanged |
| Manual QA | Akihabara, one receipt scan (tables), one simple single-column screenshot |

**CI:** no real Docling in default pytest; commit **frozen HTML snippets** from Phase 0d for UNO tests.

### 21.11 Acceptance criteria (when Phase 4v ships)

- [ ] `[Vision] extract_text` with `html_mode=layout` on Akihabara: **top banner** visibly colored (not plain body text); section headers distinguishable from body **without** relying only on font size.
- [ ] Two-column regions on Akihabara appear **side-by-side** in Writer at default page width (table-grid or equivalent).
- [ ] `html_mode=structured` (default) behavior unchanged — existing tests green.
- [ ] `insert_vision_result` log line includes `html_mode` when set.
- [ ] `make test` passes; new UNO tests pass with `soffice` available.
- [ ] User doc updated; no new required pip packages beyond current vision stack (+ `css-inline`).

### 21.12 Risks and mitigations

| Risk | Mitigation |
|------|------------|
| StarWriter strips `background-color` on `<p>` | Phase 0a UNO gate; fallback to `<td bgcolor="…">` or `<span style="…">` wrappers |
| Column heuristic wrong on irregular flyers | Default `column_mode=auto` with `single` escape hatch; show warning in `warnings[]` |
| Color sampling picks text color as background | Ring sampling + median; minimum bbox area threshold |
| Performance on large scans | Sample downscaled PNG; cap block count |
| Calc cell insert | [`insert_cell_html_rich`](../../plugin/calc/rich_html.py) may clip wide tables — document Calc limitations or disable `layout` mode on Calc until tested |
| Maintenance burden | Keep any future layout builder separate from `vision_html_export.py`; single entry `build_vision_html(document, png, params)` |

### 21.13 Rough schedule (one focused week)

| Day | Work |
|-----|------|
| **1** | Phase 0 spikes (0a–0d); fixtures; go/no-go on table-grid |
| **2** | Block color sampling + unit tests |
| **3** | Docling block walk → layout HTML; wire `html_mode=layout` |
| **4** | **Removed** (Tier C two-column band layout was removed because Docling HTML keeps reading order and table placement) |
| **5** | Template UX, docs, Akihabara manual QA, edge cases, `make test` |

### 21.14 Suggested agent prompt (when starting Phase 4v)

> Implement **Tier B block color sampling** per [recognition.md §21](recognition.md#21-visuallayout-html-fidelity-partly-shipped). Add bbox color sampling in a new layout helper (or [`vision_html_export.py`](../../plugin/vision/venv/vision_html_export.py)) gated behind `params.html_mode=layout`; do not re-add the removed Tier C band-layout grid. Reuse `prepare_html_for_lo_import`, `insert_vision_result`, and existing Docling `_convert_image_bytes(...)`. Complete Phase 0 UNO spikes first. Tests: unit fixtures + `test_format_uno.py` extensions; no real Docling in CI. **Do not** re-insert the source image or register chat tools.

## Open

- `[feature M many]` Draw and Impress text-box egress: insert OCR text near the selected graphic instead of returning text only. (§ 4b. Phase 1b Calc development plan (shipped))
- `[feature L few]` `detect_objects`, `detect_layout` and `recognize_pipeline` helpers on Ultralytics with Vision Helpers templates. (§ 9. Trusted helpers (planned API))
- `[feature M many]` `analyze_image` multi-helper LLM tool taking a helper name, params and a source (selection, named graphic or nearby file). (§ 18.2 Planned: `analyze_image` (multi-helper))
- `[feature S few]` Per-folder OCR result cache keyed by content hash, beside the embeddings cache. (§ 14. Caching)
- `[idea S few]` `perceptual_hash` helper on numpy. (§ 9. Trusted helpers (planned API))
- `[feature S many]` Context-menu entry or a Recognize Image menu item on a graphic that runs the Extract text helper. (§ 2.6 Optional follow-on UX (not Phase 1))
- `[feature S few]` Image name field in the Monaco script toolbar instead of editing `image_name` in params. (§ 3. Current code state (grounded))
- `[feature M many]` Block colour sampling for visual layout HTML: banners and panels take background and text colours sampled from the source image, behind `html_mode=layout`. (§ 21.5 Phase 1 — Block color sampling (Tier B))
- `[eng S few]` Validation spikes for visual layout HTML: StarWriter colour retention, XHTML import versus StarWriter, and table-grid columns. (§ 21.4 Phase 0 — Validation spikes (1 day, low risk))
- `[fidelity S many]` Semantic enrichment of vision HTML: list items, title versus section heading levels, and bold ALL-CAPS lines. (§ 21.7 Phase 3 — Tier A semantic enrichment (can parallel Phase 1))
- `[idea L few]` Host insert path for visual layout through vision-only style application, XHTML import, Writer text frames or an ODT fragment, if inline tables and colours are not enough. (§ 21.8 Phase 4 — Host / insert path (if Tiers B–C insufficient))
- `[feature S many]` Write the alt text or description of a graphic from its OCR summary. (§ 2.4 Applying results (host egress))
- `[feature S few]` Show the inferred language in the Preview pane or the result message, now that users cannot set it `[3437]`.
- `[eng M many]` `CodeFormulaV2` after `#4557`: the first-use download (about 611 MB) counts against the 300 s worker timeout `[4725]`; offline users fail every Docling OCR call `[4726]`; the `OCR_MODELS_MISSING` message does not name the model `[4727]`; Settings Test does not probe for excluded `transformers` versions `[4728]`; a bad `DOCLING_DEVICE` gives `VISION_ERROR` `[4742]`.
