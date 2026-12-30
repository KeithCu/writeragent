# WriterAgent Image Generation

Image generation and editing in WriterAgent uses the **same endpoint URL and API key as chat**; only the **image model** (`image_model`) differs from the text/chat model.

## Architecture

### Core image service

[`plugin/writer/images/image_utils.py`](../../plugin/writer/images/image_utils.py):

- **`EndpointImageProvider`**: requests images via `LlmClient` (routing dedicated text-to-image models to OpenRouter's dedicated Image API via `POST /api/v1/images`, falling back to standard `modalities: ["image"]` chat completions for multimodal models).
- **OpenRouter `/images` payload** ([`OpenRouterShim.build_image_request`](../../plugin/framework/client/openai_shim.py)): `output_format` is `png` (not `webp` — models such as `black-forest-labs/flux.2-klein-4b` only accept png/jpeg). When width/height map to a standard ratio within about 7% it sends `aspect_ratio` (`1:1`, `16:9`, …) plus `resolution` (`512` / `1K` / `2K` / `4K` from Base Size) and omits pixel `size` — OpenRouter 400s a paired `size` + `aspect_ratio` it considers mismatched, and Gemini image models ignore pixel `size`. Odd dimensions, including an exact 1:2 such as 512×1024, still send `size` (`WxH`) without `aspect_ratio`.
- **OpenRouter chat / `modalities: ["image"]` path** (Gemini and other multimodal image models): on **create**, adds `image_config.aspect_ratio` and `image_config.image_size` with low tier `0.5K` (not `512` — OpenRouter chat rejects `512`). On **edit** (`source_image` set), omits `image_config` so the reference image defines geometry (sidebar Base Size / Aspect Ratio are create-only). That path previously sent no size/aspect at all, so Square / 2048 in the sidebar never reached Gemini on create.
- **Grok / xAI**: `aspect_ratio` plus `resolution` (`1k` / `2k` from Base Size). No OpenAI `size`; `quality` is left at the vendor default (no Settings quality control).
- **Together**: integer `width` / `height` (Kontext: `aspect_ratio` only). The OpenAI `size` string is dropped — Together ignores it.
- **Google native**: Imagen `parameters.aspectRatio` + `imageSize` (`1K` / `2K`). Gemini `imageConfig.aspectRatio` on every image model. `imageSize` only on Gemini 3 image models and Nano Banana 2.x (`1K` / `2K` / `4K`; `512` only on `gemini-3.1-flash-image`; Flash Lite Image is `1K` only). `gemini-2.5-flash-image` does not send `imageSize`.
- **`ImageService`**: merges config defaults (base size, steps) and delegates to `EndpointImageProvider`.
- **HTTP**: image generation uses `LlmClient.image_completion` / `request_with_tools` on [`LlmHttpTransport`](../../plugin/framework/client/http_transport.py) — the same stop, connect-versus-read timeout, retry, and redaction as chat. Downloading an image URL — including OpenAI-format `data[].url` items from `/images/generations` when `b64_json` is absent, OpenRouter generated-image URLs, and the `image_download` cache — goes through `image_utils.fetch_image_url` → `sync_request(..., shared=False)` (a one-off transport closed after the request) with an explicit read `timeout` (Settings `request_timeout`; no silent default), enforces http and https schemes only, is bounded at 32 MiB, and applies the same Content-Type rejection list and magic-byte sniff. Generated base64 payloads are size-capped at 32 MiB and must sniff as a known image format; unknown bytes are not stored as `.png`. Generation sockets close on finish. Connect uses `LLM_CONNECT_TIMEOUT_SEC`. Catalog probes pass their own short read timeout at the call site.

### Tools and document insertion

[`plugin/writer/images/images.py`](../../plugin/writer/images/images.py) — `image_generate` tool (also via `delegate_to_subagent(domain="images")`):

- Text-to-image from a prompt using the configured Settings endpoint. Cancelling generation with Stop returns `USER_STOPPED`.
- Img2img when `source_image='selection'` and an image is selected in the document. Omitting `source_image` while a graphic is selected also edits in place (parent/specialist often drop the argument after rewriting an edit into a generate-new prompt). Passing any other `source_image` (e.g. file path or URL) returns `INVALID_PARAM`.
- Sizing on create uses `resolve_generation_size`: an omitted aspect ratio uses the Settings label (`image_default_aspect`) via `canonical_aspect_ratio`. `4:3` and `3:4` are calculated with their own ratios (not 3:2 or 2:3). When exactly one of `width` or `height` is passed, that side is kept as given and the other is scaled from the canonical aspect ratio without re-flooring. Explicit both sides win. When neither is passed, short side is `base_size`, long side scales by the ratio, then each side floors to a multiple of 64px (flooring at 64px minimum rather than 0px). The returned wire ratio follows the final pixels.
- On edit, the source bytes are sent unchanged (a phone photo or logo is not resampled to a vendor canvas). When `width` and `height` are omitted, output pixels use Settings `image_base_size` as the long edge and the closest standard aspect of the selection (`SizePixel`, or the frame when that is missing). The short edge is the nearest multiple of 64px that still snaps to that aspect. The on-page frame is left alone. This replaced copying the selection's pixel count: a missing `SizePixel` copied the 135mm frame (~510px) and `canonical_resolution` sent `resolution` `512`, which 1K-only models reject. An explicit `width` or `height` still scales the other side from the selection. If the provider then answers `resolution`, `size`, or `output_format` `: not supported`, the retry deletes that field and uses the provider default. A rejected `aspect_ratio` is replaced with the closest accepted ratio (dropping it would turn 16:9 into a square).
- Generated temp images (`wa-img-*` under `tempfile.gettempdir()`) are cleaned up immediately after document embedding or on insert failure.

**Sidebar Image mode** (`chat_mode = Image`, not Chat/specialist) calls `image_generate` directly — no chat LLM. With a document graphic selected, the send path passes `source_image='selection'` so the same img2img + in-place replace runs. With nothing selected, it generates and inserts a new graphic. The `[image_generate: …]` note is stored as the assistant history row on success and on a tool `status=error`.

Default **Base Size** is **1024** (vendor `1K`). Models dislike 512 / `0.5K` — OpenRouter chat rejects `image_size '0.5K'` for some Gemini image models.

**Display size is independent of generate resolution.** `insert_image` converts pixels with [`px_to_display_units`](../../plugin/doc/visual_helpers.py) and caps the longer edge at `GENERATED_IMAGE_MAX_DISPLAY_MM` (**135mm**, the old ~512px-at-96-DPI footprint); the 135 mm cap applies to generate pixels. An edit (`image_replace`) writes the frame size derived from the generate pixels. A 1024 or 1536 generate looks sharper at the same inset size; it does not map 1:1 to page millimetres (~10.7" at 96 DPI would fill a Writer page).

[`plugin/writer/images/image_tools.py`](../../plugin/writer/images/image_tools.py):

- **`image_insert`**: inserts into Writer, Calc, Draw, and Impress; stable paths are linked, temp/cache paths are embedded (when Writer Track Changes or review mode is on, embedded inserts wrap the picture in two recorded placeholders so an Insert redline is recorded, and `header`/`footer` inserts flag `style_unreviewed` when they enable the region or change `auto_height`); fractional millimetres round to the nearest 1/100 mm. Omitted dimensions preserve aspect ratio with the longer edge sized to 80 mm; specifying one dimension scales the other proportionally; specifying both sets both. Sizes must be greater than 0. Writer letterheads use `target=header`/`footer`; omitted `style` uses `Standard` when a page uses it, otherwise the style of the first page (same rule as the page tools). A different-first-page logo needs the header (or footer) on and `first_is_shared=false` set together first, then `target=header_first`/`footer_first` (otherwise the insert is refused with `INVALID_PARAM`; same `AS_CHARACTER` + `auto_height` path). Draw/Impress take millimetres (`page`, `x_mm`, `y_mm`; omitted x/y centers on the page). Calc `page` is a sheet index; `x_mm`/`y_mm` are ignored on Calc. `image_list` reports `sheet_index` and `sheet_name` on Calc, and image management tools (`image_get_info`, `image_set_properties`, `image_crop_and_highlight`, `image_delete`, `image_replace`) accept optional `sheet_index` when addressing graphics across sheets (advertised in the schema only when the document type is Calc or unknown). Locator and paragraph targets are rejected on non-Writer documents with `UNSUPPORTED_DOC_TYPE`.
- **`image_delete`**: removes the graphic object from the document (when Writer Track Changes recording or review mode is on, deletes text graphics as a tracked change and refuses with `IMAGE_DELETE_NOT_TRACKABLE` if LibreOffice cannot record it); any enclosing frame created by `image_insert_frame` is a separate object.
- **`replace_graphic_source` / `image_replace`**: replace sets `GraphicURL` / `Graphic` on the existing object and does not dispatch `.uno:InsertGraphic`. A user-file link is insert-only. `image_replace` with only one of `width_mm` / `height_mm` scales the other side from the current size. Replacement leaves the anchor alone and clears a non-zero crop. Because LibreOffice cannot record an in-place picture replacement as a tracked change, Writer `image_replace` and in-place `image_generate` return `tracked: false` with a `warning` when recording or review mode is on.

`image_download`, and the URL paths of `image_insert` and `image_replace`, fetch on the tool worker (`is_async`). LibreOffice document changes still go through `_run_on_main`. Fetching an image URL enforces http and https schemes only; uses the shared HTTP transport (verified TLS, with the local-host self-signed retry, 15 s connect, Settings read timeout, retries on 429/503/529, five redirects, 32 MiB cap); Stop aborts the wait. `image_download` has no TLS opt-out. Downloaded images are cached for up to 24 hours under a 256 MiB directory cap, saved with their sniffed format suffix. Only bodies with recognized image magic bytes are replaced into the cache directory; failed, partial, or non-image bodies are unlinked. After the file is on disk, the document write is unscoped, same as `image_generate`.
- **Writer body cursor**: `cursor_for_writer_view` clones via `vc.getStart()` on the host XText. Passing the ViewCursor itself to `createTextCursorByRange` (the #796 `clone_text_range(vc)` path) raises a bare `RuntimeException` on a plain Writer body. Nested table/frame XText still clones on `vc.getText()`, not `model.getText()`. Non-`AT_PAGE` page numbers in `image_list` use the view cursor, the position is saved via `getStart()`, and a failed save skips the page instead of moving the caret.
- **Horizontal position of an inline picture**: Writer ignores `HoriOrient` on an `AS_CHARACTER` picture or frame. When `image_set_properties` or `frame_set_properties` gets `hori_orient` left/center/right and keeps that anchor, it sets the paragraph's `ParaAdjust` if the object is alone in its paragraph (floating objects and spaces do not count against that), and otherwise changes nothing and returns `OBJECT_IN_TEXT_LINE` (`inline_alignment` in `plugin/writer/specialized/textframes.py`).
- **Compound undo**: `insert_image`, `insert_image_at_locator`, `insert_image_into_header_footer`, and `replace_graphic_source` wrap document mutations in `WriterCompoundUndo` so one Ctrl+Z reverts the whole insert or edit (gallery writes stay outside the group). `insert_image_into_header_footer` turns the region and its auto height on only when they are off, because every page-style write empties the undo stack; `image_insert` then warns that the history was cleared, including when the insert fails. A failed `image_set_properties` undoes that tool's undo step when the undo manager opened it. LibreOffice records no undo step for some picture values set through UNO, so `picture_undo_names` lists what WriterAgent records itself: the crop for a Writer picture frame, and the picture data, size and crop for a picture on a Writer draw page (Writer records that shape's title and description).
- **`get_selected_image_base64`**: extracts selected image for img2img. A selected Writer header picture layout copy is mapped to its master first (`selected_graphic_object`).
- **`add_image_to_gallery`**: optional Media Gallery add after generation.

### Cropping and highlighting a picture (`image_crop_and_highlight`)

[`plugin/writer/images/image_mark.py`](../../plugin/writer/images/image_mark.py) backs the `image_crop_and_highlight` tool in `images.py`. It cuts a picture down to a `crop_box` and draws `highlights` (`highlight` = yellow highlighter, `box` = red outline outside the text, `underline` = red line under it). Every box is `[x, y, width, height]` in the picture's own pixels (`image_get_info` → `width_px`/`height_px`), or `units='percent'` when the agent only sees a scaled copy. An unmeasurable picture (no `SizePixel` or `Size100thMM`) reports null `width_px` / `height_px` in `image_get_info`, and crop returns `INVALID_PARAM` without baking. Baking is capped at 40 megapixels (`MAX_BAKE_PIXELS = 40_000_000`); regions exceeding the cap are rejected with `INVALID_PARAM` before launching scratch Draw rendering, and oversized intermediate BMPs abort before memory allocation. The scratch page scale rises above 10 units/px for small pictures (keeping `LogicToPixel` rounding leaks in `GraphicExporter` to about one pixel) and drops below 10 units/px for a very wide or tall region that would exceed Draw's page maximum; a region that does not fit even at 1 unit/px is rejected as INVALID_PARAM. It exists because `crop_*_mm` and loose drawing shapes made the agent convert pixels into page millimetres, so crops and marks landed off target.

- **Baked, not layered.** The result replaces the picture's `Graphic` (embedded PNG, link dropped, `GraphicCrop` reset). The marks cannot drift, and the cut-away part is not kept in the file. Without `crop_box` or `width_mm`, the frame keeps its exact size unless a negative crop padded it (the padding is dropped and not counted as stretch, so such a frame changes size). When cropped or resized, it keeps its width (or `width_mm`) and the height follows the region's aspect ratio multiplied by any previous stretch (shown height over the height the visible pixels would give). If resetting `GraphicCrop` or setting `Size` fails, the tool restores the previous `Graphic` (and previous crop on size failure) to avoid leaving an inconsistent graphic in the frame.
- **Rendering.** A hidden Draw page the size of the region holds the whole picture, shifted by `-x, -y`, plus the box and underline rectangles. `GraphicExportFilter` exports that page as a PNG at exactly the region's pixel size, and the page edge clips everything else. The tool does **not** set `GraphicCrop` on the Draw shape. That crop is measured in 1/100 mm of a size LibreOffice derives from the screen DPI when the file has none (a JPEG reports `Size100thMM` 0, and Writer's `ActualSize` was about 92 DPI on a Mac), so it cut the wrong rows.
- **Highlighter = multiply.** Draw has no blend modes, and translucent yellow turned the letters olive. So the PNG makes a round trip through a BMP: `GraphicProvider` MIME type `image/x-MS-bmp`, case-sensitive (`image/bmp` writes nothing). `multiply_bmp` multiplies the color into the raw pixels: paper turns yellow and ink stays black. The PNG export honours `PixelWidth`/`PixelHeight` only when `FilterData` is a typed `uno.Any` passed through `uno.invoke`; the BMP export ignores them.
- **Existing crop.** Without `crop_box`, the visible part of an already-cropped picture is kept. Its crop is read against the frame's `ActualSize`, not `Size100thMM`. Undo restores the original picture, size and that earlier crop.
- Draw/Impress pictures work too. `image_list`/`image_get_info` read their size with `getSize()`, because shapes have no `Size` property and used to be skipped.

## Model naming

| Key | Role |
|-----|------|
| `text_model` | Chat/text model (also exposed to `LlmClient` as `"model"` via `get_api_config()`). Writes use `set_text_model()`; recent ids per endpoint live in `model_lru@<endpoint>`. |
| `image_model` | Model id for image generation on the configured endpoint. Writes use `set_image_model()`. Catalog defaults (when unset): OpenRouter `google/gemini-3.1-flash-lite-image`; Together `black-forest-labs/FLUX.2-dev`. |
| `image_model_lru` | Recent image model ids for Settings and sidebar comboboxes. |

Google Gemini ids are used without a leading `models/` prefix; older saved configs that store `models/…` are read the same way on Google's host (other endpoints keep `models/…` unchanged).

## Settings UI

**General tab** ([`SettingsDialog.xdl.tpl`](../../extension/WriterAgentDialogs/SettingsDialog.xdl.tpl)): endpoint, API key, **Text/Chat Model**, **Image Model**, audio model, temperature, max tokens, additional instructions. Switching the endpoint to a different provider clears leftover model combobox text (Text/Chat, image, STT) so a previous provider's slug is not kept; populate then shows that provider's LRU/defaults. The image combo reads the process memo from the startup catalog fetch (Test Connection is what fetches again): OpenRouter ``/v1/images/models``, Together ``type=image``, and for other hosts the same keyword filter as the image fetch (``flux``, ``sdxl``, …) taken from that ``/v1/models`` response (an Open WebUI host uses ``/api/models``, the chat suffix, not ``/v1/models``). The Text/Chat combo (Settings, sidebar and eval dashboard) leaves out ids whose ``/v1/models`` row declares a non-text output: a Together ``type`` of ``image``, ``audio``, ``transcribe``, ``video``, ``embedding``, ``moderation`` or ``rerank``, or an ``output_modalities`` list without ``text``; the image and speech combos still read the full catalog. See [`uno-dialogs.md`](../framework/uno-dialogs.md) (`EndpointCombinedListener._apply_dropdowns`).

**Image tab**: base size, aspect ratio (same five labels as the sidebar Image-mode dropdown: Square, Landscape 16:9, Portrait 9:16, Landscape 3:2, Portrait 2:3), steps, seed, auto gallery, insert frame.

**Chat sidebar** ([`ChatPanelDialog.xdl`](../../extension/WriterAgentDialogs/ChatPanelDialog.xdl)): text model and image model comboboxes; additional instructions come from config only (Settings).

## Config keys used by `image_generate`

| Config key | Role |
|------------|------|
| `image_model` | Image model on the chat endpoint (fallback: text model / provider defaults). |
| `image_base_size` | Default generate resolution (pixels; default 1024). On-page display is capped at 135mm on the longer edge. |
| `image_default_aspect` | Default aspect ratio for the tool. |
| `image_steps` | Steps passed to the endpoint when &gt; 0. |
| `image_auto_gallery` | Add generated images to Media Gallery. |
| `image_insert_frame` | Wrap inserted images in a frame (anchored `AS_CHARACTER` while Track Changes recording is on so Reject removes the frame and its content). |
| `request_timeout` | Read/stall budget for `image_completion` and generated-URL downloads (same Settings knob as chat). Connect uses the shorter shared connect timeout. |
| `seed` | Reserved for future local generation backends. |

After a successful endpoint generation, the model used is pushed into `image_model_lru`.

## Img2img (edit selected image)

Single `generate_image(prompt, source_image=...)` API. Per-dropdown wire format, gaps, and coding notes: [Image edit by Settings endpoint](#image-edit-by-settings-endpoint).

| Backend | How edit works today |
|---------|----------------------|
| **OpenRouter** | Dedicated `/api/v1/images` (image-only models such as `black-forest-labs/flux.2-klein-4b`): `input_references` with a `image_url` data URL. Chat-completions multimodal path (`modalities: ["image"]`) still sends the source as a user `image_url` part. |
| **Together / Grok / Google Gemini image / Ollama** | Same `image_completion` / `build_image_request` path as create, with per-shim edit fields (table below). |
| **Other dropdown / custom OpenAI-compat** | Same path. Today we still send top-level `image_url`; research says **omit** it unless that server documents an edit field (see Remaining). |

Tool usage: pass `source_image='selection'` with an image selected in the document. If `source_image` is omitted and a graphic is selected, `image_generate` treats that as an in-place edit. Clear the selection to create a new image. Passing any other value returns `INVALID_PARAM`. Generation uses the configured Settings endpoint (knobs such as `provider` and `strength` are not part of the tool schema).

The **parent** main agent is steered in `IMAGE_EDIT_TASK_RULE` (`DELEGATE_SPECIALIZED_TASK_PARAM_HINT` and `WRITER_IMAGES_RULES`): when the user wants to edit/change/restyle an existing or selected image, the `delegate_to_subagent` `task` must keep the user's edit wording so the specialist edits that picture in place with those words; a generate-new paraphrase (“Generate an image of … dressed as a wizard”) leads it to restyle with the wrong prompt or to delete and insert a new picture.

The images specialist is steered by `IMAGE_EDIT_TOOL_RULE` in `images_specialized_sub_agent_hint()` plus `IMAGES_SPECIALIZED_EXAMPLES` (`writer:images` / `calc:images` / `draw:images`): call `image_generate` with `source_image='selection'` and the user's edit wording so img2img + `image_replace` keep the graphic in the same frame (an omitted `source_image` with a graphic selected also edits in place; deleting then generating a new one inserts a different picture).

## Image edit by Settings endpoint

Follow-up after the OpenRouter img2img fix (`input_references` on `POST /api/v1/images`). The Settings **endpoint combobox** is `ENDPOINT_PRESETS` in [`plugin/framework/client/model_fetcher.py`](../../plugin/framework/client/model_fetcher.py). Together, Grok, Google Gemini image models, and Ollama now send the selected graphic on edit; remaining presets have no documented edit field on the routes we call (vendor research in the table and [Remaining](#remaining-coding-brief)).

### Did the OpenRouter fix change create?

**No.** [`OpenRouterShim.build_image_request`](../../plugin/framework/client/openai_shim.py) only adds `input_references` when `image_url` or `source_image` is set. A create call (prompt only) still sends `prompt`, `model`, `n`, `output_format: png`, and optional `size` — same as before. The chat-completions path (`modalities: ["image"]`) was not touched; it already attached the source as a user `image_url` part for non-image-only models.

The previous bug was OpenRouter-specific: a top-level `image_url` on `/api/v1/images` is ignored (HTTP 200, text-only prompt tokens), so Flux generated a new picture. Other shims were not part of that commit.

### How edit is routed today

`image_generate` still extracts selection base64 and calls `ImageService.generate_image(..., source_image=b64)`. The selection PNG is capped at `IMAGE_DOWNLOAD_MAX_BYTES` (32 MB); a larger selection returns `INVALID_PARAM` before any base64 encoding. Then [`EndpointImageProvider.generate`](../../plugin/writer/images/image_utils.py):

| Config | Path | Source image on the wire |
|--------|------|--------------------------|
| OpenRouter + image-only model (`is_image_only_model`) | `LlmClient.image_completion` → `OpenRouterShim` → `POST /api/v1/images` | **`input_references`** (fixed) |
| OpenRouter + multimodal image model | `make_chat_request` + `modalities: ["image"]` | User content: text + `image_url` data URL |
| Together / Grok / Google / Ollama | `image_completion` → that provider’s `build_image_request` | Together `reference_images` (Kontext: `image_url`); Grok `POST /images/edits`; Gemini `inlineData`; Ollama `images[]` |
| Official OpenAI (`api.openai.com`) | `image_completion` → `OpenAIShim` | Create: `/images/generations` (no source field; GPT Image omits `response_format`). Edit: `/images/edits` JSON `images[].image_url`. `dall-e-2` and `dall-e-3` raise. |
| Other dropdown / custom URL | `image_completion` → `BaseProviderShim` | Create-only (`POST /images/generations` without `image_url`); edits (`source_image` or `image_url`) raise `ValueError` |

`strength` is copied into `generate_image` kwargs and then ignored by every shim.

### Per-preset: what we send vs what the vendor wants

“Uses source?” means: if the user has a graphic selected, does the HTTP body include it in a field the vendor documents for img2img? Not “did we live-test this model.”

| Settings preset | Shim | Create (today) | Edit (today) | Uses source? | Vendor edit API (for later coding) |
|-----------------|------|----------------|--------------|--------------|-------------------------------------|
| **OpenRouter** | `OpenRouterShim` | `POST /api/v1/images` or chat `modalities: ["image"]` | Dedicated: `input_references: [{type: image_url, image_url: {url}}]`. Chat: user `image_url` part. | **Yes** (after the fix, for models that advertise references) | Already the documented field. Cap count from `GET /api/v1/images/models` (`supported_parameters.input_references`, e.g. flux.2-klein-4b is 0–4). |
| **Together AI** | `TogetherShim` | `POST …/images/generations` with integer **`width`/`height`** (not OpenAI `size`). Kontext: **`aspect_ratio`** instead. | Same URL. Non-Kontext: **`reference_images: [data URL]`** (no `image_url`). Model id contains `kontext`: top-level **`image_url`**. | **Yes** | [Together reference images](https://docs.together.ai/docs/inference/images/reference-images). Default `black-forest-labs/FLUX.2-dev` (and catalog option `google/flash-image-2.5`) is array-only. |
| **X.ai (Grok)** | `GrokShim` | `POST /v1/images/generations` (omitted model defaults to `grok-imagine-image-2.0`; `response_format: b64_json`, **`aspect_ratio`** + **`resolution`** `1k`/`2k`; no `size` / `quality` / `steps`) | `POST /v1/images/edits` JSON `image: {url, type: image_url}` plus the same aspect/resolution. Does not send `image_url` on `/images/generations`. Keeps the caller’s `image_model`. `steps` is not an xAI Images field. | **Yes** | xAI [image editing](https://docs.x.ai/developers/model-capabilities/images/editing) (JSON, not OpenAI multipart). |
| **Google Gemini** | `GoogleShim` | Imagen: native `:predict` with `aspectRatio` + `imageSize` (`1K`/`2K`). Gemini: `:generateContent` with `responseModalities: [IMAGE, TEXT]` and `imageConfig.aspectRatio`. `imageSize` only for Gemini 3 image models and Nano Banana 2.x (`512` only on `gemini-3.1-flash-image`; lite is `1K`). `gemini-2.5-flash-image` omits `imageSize`. A leading `models/` is stripped and the id is lowercased. Text prompt only. | Gemini: `:generateContent` with an `inlineData` part (`mimeType` + raw base64) next to the text. An `http(s)` URL raises. **Imagen + source raises** (create-only; would otherwise replace the graphic with a new image). The Imagen check is case-insensitive. | **Yes** (Gemini image models) | Imagen `:predict` stays text-to-image. Dropdown URL `…/v1beta/openai` is stripped; the shim talks native REST. Native requests authenticate with `x-goog-api-key` only; Google answers 401 when they also carry `Authorization: Bearer <API key>`. |
| **Local (Ollama)** | `OllamaShim` | `POST /api/generate` `{model, prompt, stream: false, width, height}` | Same URL plus **`images: [raw base64]`** (no data-URL prefix, no `image_url`). An `http(s)` URL raises. | **Yes** | [Ollama generate](https://docs.ollama.com/api/generate) `images` array is base64, not a URL. Width/height are top-level, not inside `options`. |
| **Local (LM Studio)** | `BaseProviderShim` | `POST …/images/generations` | raises (create-only) | **No** (docs list no images API) | **None.** Official OpenAI-compat is `/v1/models`, `/v1/responses`, `/v1/chat/completions`, `/v1/embeddings`, `/v1/completions` only ([LM Studio OpenAI compat](https://lmstudio.ai/docs/developer/openai-compat)). No `/v1/images/generations` or `/v1/images/edits`. Chat `image_url` parts are vision **in** for VLMs, not image **output**. A loaded third-party plugin might add an images route, but first-party server does not. Create today is likely HTTP 4xx, not silent ignore. |
| **Mistral** | `BaseProviderShim` | `POST …/images/generations` | raises (create-only) | **No** | **None on `/images/*`.** Image **output** is the built-in `image_generation` tool: Conversations (`tools: [{type: "image_generation"}]` + agent, then download via Files) ([Image Generation](https://docs.mistral.ai/studio/agents/agent-tools/image_generation)) and Chat Completions with the same tool type ([cookbook](https://docs.mistral.ai/cookbooks/mistral-connectors-05-connectors-in-completions)). Work UI can iterate on a previous image or an upload; that is product chat, not a REST img2img field. No `POST /v1/images/generations` or `/edits`. |
| **Groq** | `BaseProviderShim` | same | raises (create-only) | **No** | **None — vision/chat only.** [API reference](https://console.groq.com/docs/api-reference) lists Chat, Responses, Audio, Models, Batches, Files — no Images. [Vision](https://console.groq.com/docs/vision) and [Responses](https://console.groq.com/docs/responses-api) take image **input** and return **text**. Model cards (e.g. [Qwen 3.8 27B](https://console.groq.com/docs/model/qwen/qwen3.8-27b)): Input text+images, Output text. |
| **DeepSeek** | `BaseProviderShim` | same | same | **No** | **None — vision/chat only.** Models are `deepseek-flash` / `deepseek-v4-pro` ([pricing](https://api-docs.deepseek.com/quick_start/pricing)). Flash accepts image **input** on Chat Completions (`content[].image_url`) ([Vision](https://api-docs.deepseek.com/guides/vision)); output is text. No `/images/generations` or `/images/edits`. |
| **Cerebras** | `BaseProviderShim` | same | same | **No** | **None — vision/chat only.** [Image Inputs](https://inference-docs.cerebras.ai/capabilities/image-inputs): Chat Completions `image_url` data URI (PNG/JPEG). FAQ: “Can I generate images? **No**, only image input is supported. The model returns text only.” |
| **Anthropic** | `AnthropicShim` (inherits default image builder) | `POST …/images/generations` (Anthropic does not serve this) | raises (create-only) | **No** | **None — vision/chat only.** [API overview](https://platform.claude.com/docs/en/api/overview): Messages, Batches, Token Counting, Models — no Images API. [Models overview](https://platform.claude.com/docs/en/about-claude/models/overview): “text and image **input**, text **output**.” [Vision](https://platform.claude.com/docs/en/build-with-claude/vision) is `image` content blocks (`base64` / `url` / `file_id`) → text. Capability flag is `image_input`, not image output. |
| **NVIDIA NIM** | `BaseProviderShim` | `POST …/images/generations` | raises (create-only) | **No** on the dropdown host | **Two products.** Settings URL `https://integrate.api.nvidia.com/v1` is NVIDIA’s OpenAI-compat **LLM** catalog (chat/completions), not Visual GenAI — docs do not list `/images/*` there. Self-hosted [Visual Generative AI NIM](https://docs.nvidia.com/nim/visual-genai/latest/getting-started.html): `POST /v1/images/generations` (JSON create) and `POST /v1/images/edits` (**JSON**, not OpenAI multipart) with **`image`**: data URL string or array, plus model-specific `mode` / `preprocess_image` / `steps` / `seed`. Hosted catalog visual models are a third path: `POST https://ai.api.nvidia.com/v1/genai/{org}/{model}` with `prompt` + `image` + `mode` (`Image Generation` \| `Image Editing`) ([flux.2-klein-4b infer](https://docs.api.nvidia.com/nim/reference/black-forest-labs-flux_2-klein-4b-infer)). Top-level `image_url` is **not** the documented field on any of these. |
| **Z.ai** | `BaseProviderShim` | `POST {base}/api/paas/v4/images/generations` | raises (create-only) | **No** (field not documented) | **Create only.** [Generate Image](https://docs.z.ai/api-reference/image/generate-image): `POST https://api.z.ai/api/paas/v4/images/generations`, `Content-Type: application/json`, body `model` (`glm-image` \| `cogview-4-250304`), `prompt`, optional `quality`, `size`, `user_id`. Response `data[].url` is downloaded via `fetch_image_url`. No `image_url` / `image` / `images` / `/images/edits`. [GLM-Image](https://docs.z.ai/guides/image/glm-image) input modality is **text**. GLM-4.xV is vision-in via `/chat/completions`, not img2img. Edits raise in `BaseProviderShim` instead of sending `image_url`. |

Custom typed URLs (not a preset label) use the same detection as chat (`get_provider_from_endpoint` / `PROVIDERS` in [`auth.py`](../../plugin/framework/client/auth.py)) and fall through to `BaseProviderShim` unless the host matches ollama / openrouter / xai / google / anthropic / openai / together.

OpenAI’s own host is in `PROVIDERS` and Quick Setup but **not** in the Settings dropdown. **`OpenAIShim` is registered only for provider `openai`.** Create stays `POST /v1/images/generations`. GPT Image names (anything that does not start with `dall-e`, including an omitted model and `chatgpt-image-latest`) omit `response_format` and use `1024x1024`, `1536x1024`, or `1024x1536`. `dall-e-2` / `dall-e-3` create keeps `response_format: b64_json` and the legacy sizes. Edit is `POST /v1/images/edits` JSON `{prompt, n, size, images: [{image_url: "<data URL>"}]}` with `model` only when set ([Create image edit](https://developers.openai.com/api/reference/resources/images/methods/edit), [Create image](https://developers.openai.com/api/reference/python/resources/images/methods/generate/)). `dall-e-2` and `dall-e-3` edits **raise**. Other hosts use `BaseProviderShim`: create only. An edit raises. Multipart `image=@file`, `mask`, and `input_fidelity` are not sent.

### Same failure mode as OpenRouter

A server that ignores unknown JSON keys on `/images/generations` would return HTTP 200 with a new image. Together / Grok / Gemini image / Ollama / official OpenAI send a documented edit field; Imagen, `dall-e-2`, `dall-e-3`, and `BaseProviderShim` raise on any source instead. Z.ai, self-hosted Visual GenAI NIM (edit field `image`), and custom create-only servers hit this `BaseProviderShim` refusal.

LM Studio / Groq / DeepSeek / Cerebras / Anthropic / Mistral / NVIDIA `integrate.api.nvidia.com` typically **fail the request** (no `/images/*`) rather than silently creating.

### Remaining (coding brief)

Vendor docs as of 2026-09-14. Not live-tested here. Do **not** add a new `ImageProvider` or a second HTTP client unless noted. Prefer: send a documented edit field, or **raise / skip edit** (Imagen pattern) instead of `image_url` on `/images/generations`.

| Provider | Action | Request a shim would send | Why |
|----------|--------|---------------------------|-----|
| **OpenAI** (`api.openai.com`, not in dropdown) | **Done** (`OpenAIShim` for provider `openai`) | **Create:** GPT Image omits `response_format` and sends `1024x1024`, `1536x1024`, or `1024x1536`. `dall-e-*` create keeps `response_format: b64_json` and the legacy sizes. **Edit:** `POST {api_path}/images/edits` JSON `{prompt, n, size, images: [{image_url}]}` (no `response_format`). `dall-e-2` and `dall-e-3` + source raise. | Official Images API. Other hosts use `BaseProviderShim`: create only. An edit raises. Optional later: `mask`, `input_fidelity`. |
| **Z.ai** | **Done** (`BaseProviderShim` refuses edits) | **Create:** already the documented route — `POST /api/paas/v4/images/generations` JSON `{model: "glm-image"\|"cogview-4-250304", prompt, size?, quality?}`. **Edit:** raises in `BaseProviderShim` instead of sending `image_url`. | [Generate Image](https://docs.z.ai/api-reference/image/generate-image) has no source-image field and no `/images/edits`. Sending `image_url` is the OpenRouter failure mode. |
| **NVIDIA NIM** (dropdown `integrate.api.nvidia.com/v1`) | **Skip** | Do not call `/images/generations` or `/images/edits` on this host. Chat/LLM catalog only. | Visual GenAI is a different product/URL. Hitting `/images/*` here is not documented. |
| **NVIDIA Visual GenAI NIM** (self-hosted, e.g. `http://localhost:8000/v1`) | **Implement** only if we detect this server (or user pastes that base); still `build_image_request`, no new `ImageProvider` | **Create:** `POST /v1/images/generations` JSON `{model, prompt, n, response_format: "b64_json", steps?, seed?}`. **Edit:** `POST /v1/images/edits` JSON `{model, prompt, image: "data:image/png;base64,…", n, response_format: "b64_json"}`. FLUX.2-klein-4B / Qwen-Image-Edit-2509+ accept `image` as an **array** of data URLs (we only have one selection). FLUX.1-dev / SD3.5 Large edits also want `mode: "canny"\|"depth"` and `preprocess_image: true` — without those, ControlNet variants are not img2img in the Kontext sense. Native `POST /v1/infer` (`artifacts[].base64`) is the same models, different envelope; OpenAI-compat is enough. | [Getting started](https://docs.nvidia.com/nim/visual-genai/latest/getting-started.html), [Image Editing API](https://docs.nvidia.com/nim/visual-genai/latest/api/openai-image-editing.html). Field is **`image`**, not `image_url`. |
| **NVIDIA hosted catalog** (`ai.api.nvidia.com/v1/genai/…`) | **Skip** (does not fit default `{endpoint}{api_path}/images/*`) | Would be `POST https://ai.api.nvidia.com/v1/genai/{org}/{model}` JSON `{prompt, mode: "Image Editing", image: ["data:image/png;base64,…"], width, height, steps, seed}`. Preview playground may restrict `image` to `data:image/png;example_id,N`. | Different path and envelope than `BaseProviderShim`. Out of scope unless we special-case that host. |
| **LM Studio** | **Skip** | No images request. If we want a hard fail instead of a 404 create: raise when `image_model` is used against this preset. | [OpenAI compat table](https://lmstudio.ai/docs/developer/openai-compat) has no `/images/*`. Vision chat ≠ img2img. |
| **Mistral** | **Skip** | Do not POST `/images/generations`. A later connector (new complexity) would be Chat Completions or Conversations with `tools: [{type: "image_generation"}]`, then download the file/URL from the tool result — still **create**, not a documented REST edit field. | Agents/Conversations tool, not Images API. |
| **Groq** | **Skip** | No `/images/*`. | Vision-in / text-out only. |
| **DeepSeek** | **Skip** | No `/images/*`. | Vision-in / text-out only. |
| **Cerebras** | **Skip** | No `/images/*`. | Docs: cannot generate images. |
| **Anthropic** | **Skip** | Do not POST `/images/generations`. Messages vision remains chat-only. | No first-party image generate/edit in 2026 docs. |
| **Custom OpenAI-compat** (LM Studio already covered; llama.cpp, vLLM, ComfyUI proxies, openedai-images-flux, …) | **Safe default: create only** | **Create:** `POST /v1/images/generations` JSON `{prompt, model, n, size, response_format}` — **omit** `image_url` unless that server’s docs name it. **Edit:** only if the operator documents `/v1/images/edits` (then match **their** field: OpenAI JSON `images[]`, NVIDIA JSON `image`, multipart `image=@file`, A1111-style `denoising_strength`, etc.). If unknown: raise or create-without-replacing rather than send a guessed field. | Unknown servers often ignore extra JSON keys (**HTTP 200 + new image**) or 404 the path. llama.cpp / vLLM typically implement chat, not Images. Dedicated image proxies vary; do not assume OpenAI `image_url` on generations. |

#### `strength`

Tool default is `0.75`; **we send it nowhere today** (`generate_image` kwargs, then ignored). Emit later only where the **route we actually call** documents a denoising/strength field.

| Backend | Documented strength-like field on our route? |
|---------|-----------------------------------------------|
| OpenRouter `/api/v1/images` `input_references` | **No** |
| Together `/images/generations` `image_url` / `reference_images` | **No** (has `guidance_scale`, `steps` — prompt adherence / diffusion steps, not img2img strength) |
| xAI `/images/edits` | **No** |
| Google Gemini `:generateContent` / Imagen `:predict` | **No** |
| Ollama `/api/generate` `images[]` | **No** |
| OpenAI `/images/edits` | **No** — use `input_fidelity`: `high` \| `low` if we expose a similar control |
| Z.ai `/images/generations` | **No** (and no edit route) |
| NVIDIA Visual GenAI `/images/edits` | **No** `strength` — `cfg_scale`, `steps`, `seed`, and ControlNet `mode` |
| NVIDIA hosted `/genai/…` | **No** `strength` — `cfg_scale` (often pinned), `steps` |
| LM Studio / Groq / DeepSeek / Cerebras / Anthropic / Mistral | **N/A** (no image-output route) |
| Custom A1111 / some local diffusion proxies | **Sometimes** `strength` or `denoising_strength` (0–1) — only if that server’s docs say so; not the OpenAI Images schema |

## Future Work

### OpenRouter Image Generation Enhancements
- **Support Additional Parameters**: Settings UI and payload already send `aspect_ratio` / `resolution` (and chat `image_config.aspect_ratio` / `image_size`) derived from Aspect Ratio and Base Size. `quality` is left at the vendor default (no Settings quality control). Still unused: `background` (auto/transparent/opaque), `output_format` (png/webp besides the OpenRouter png default), and `output_compression`.
- **Image Model Metadata Checking**: Call `GET https://openrouter.ai/api/v1/images/models` (or filter `/api/v1/models` by `output_modalities=image`) dynamically to discover supported parameters (e.g., specific resolutions, aspect ratios) and populate/validate settings.

## Related docs

- Endpoint HTTP details: [`plugin/framework/client/llm_client.py`](../../plugin/framework/client/llm_client.py)
- Sidebar / direct-image mode: [`../chat/sidebar-implementation.md`](../chat/sidebar-implementation.md)
- **Planned local backends:** [diffusers-comfyui-dev-plan.md](diffusers-comfyui-dev-plan.md) — **ComfyUI** (new backend); local images via **Ollama/endpoint** already supported

## Open

- `[feature S few]` Send the remaining OpenRouter image parameters `background`, `output_format` choice and `output_compression`, with Settings controls where useful. (§ Future Work)
- `[feature M few]` Parse and validate per-model supported resolutions and aspect ratios from OpenRouter's `/api/v1/images/models` metadata (`plugin/framework/client/model_fetcher.py` `fetch_available_image_models` already fetches `/v1/images/models` for model IDs). (§ Future Work)
- `[fidelity S few]` Stop sending top-level `image_url` on generic OpenAI-compatible `/images/generations` (Z.ai, custom servers) and raise or create-only instead, so a create-only server cannot silently replace the selected graphic. (§ Remaining (coding brief))
- `[fidelity M few]` Support self-hosted NVIDIA Visual GenAI NIM image create and edit through the existing image request builder, if that server is detected. (§ Remaining (coding brief))
- `[fidelity S few]` Send OpenAI `mask` and `input_fidelity` on edits, and a strength field only where a route documents one. (§ Remaining (coding brief))
- `[idea L few]` Wire the reserved `seed` parameter once a local generation backend exists. (§ Config keys used by `image_generate`)
