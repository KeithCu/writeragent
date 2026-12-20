> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Decoders and foreign importers

## Bytes handed to a decoder

A header pre-check holds only where the header reader and decoder agree. Before accepting a format, read the vcl reader and bundled library limits, then complete this table in the plan:

| Question, per accepted format | Example of the miss |
|---|---|
| Does the size detector read the bytes the decoder allocates from? | PNG: detector reads fixed offsets; decoder takes a chunk before IHDR. GIF: detector reads logical screen; decoder allocates each frame's size |
| Can the file trigger decoding something else? | SVG `data:` images in any format; PNG `msOG` (embedded GIF); BMP trailer starting an animation reader |
| What does the decoder store/allocate per item regardless of pixel size? | PNG zTXt, iTXt, iCCP (8 MB each, ~1,000 allowed); APNG fcTL/fdAT stored even without acTL |
| What loops are worse than linear? | GIF frames (800,000 1-px frames); sorted insert per fdAT chunk (quadratic) |
| What happens on truncated or corrupt data? | PNG, JPEG, GIF return a partial image as success. A JPEG hitting vcl's 100-scan limit, or header-only, decodes as a black image of declared size—"bounded by 100 scans" is not refusal |
| Does another detector claim the bytes first? | WebP with `<svg` in the first 8 KiB detects as SVG |
| What are the library's compiled limits, and does vcl set any? | libpng `USER_CHUNK_MALLOC_MAX` and `USER_CHUNK_CACHE_MAX`; vcl sets none |
| What bounds CPU time, and is it ours or inherited? | JPEG: only vcl's 100-scan limit bounds a progressive 16 Mpx file |
| Where do allocation failures go? | vcl catches `std::bad_alloc` and reports plain decode failure, so bitmap OOM is not retried |
| Does a later re-decode use the same format? | Swap-in uses `GfxLink::LoadNative` with the link's own type; check any new path |
| Does the decoder re-parse its header on each incremental feed? | vcl feeds libwebp 4096 B at a time; libwebp restarts VP8L header on each append (quadratic: 11.5 MiB takes 45 s) |
| Does it keep inflating/decompressing after image completion? | GIF LZW clears `bOverreadBlock` per block (12 MiB 64x64 GIF decompresses/drops 30 GiB). PNG IDAT after last row inflates and drops |
| What allocates per header field rather than per pixel? | WebP prefix groups: 65,536 groups × 5,004 codes = 1.3 GiB from 295 KiB |
| Does format detection scan the whole file before our bound runs? | `Detect(true)` calls `IsGIFAnimated`, walking every frame |

- **Allowlist:** walk the container and accept only named structure (PNG: IHDR first length 13, fixed chunk set with count/size bounds, then IEND); refuse everything else. Err toward over-refusal.
- **Three bounds:** pixels, items (frames, chunks), and bytes before decode. Each is a named constant tested at 0, 1, and limit + 1.
- **Keep the post-decode check** as a backstop; comment which inputs only it catches (or none).
- **Probe the library** for every acceptance claim ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)) and worst accepted decode time per format. Name inherited vcl/library limits—including inflating/dropping trailing data (PNG IDAT, GIF LZW)—in code comments and README.
- **Reject formats whose bound needs more than a short header walk.** Examples: WebP (prefix groups, header re-parse per feed) and GIF (trailing LZW, detector frame walk).
- **Justify each allowlist row by writer** (matplotlib, Pillow). Harmless fixed-size chunks emitted by common writers (gAMA, sRGB, cHRM) are plan decisions, not fix-round additions.
- **Run every real producer output mode through the allowlist in round 0:** matplotlib default; Pillow with and without color profile (Pillow emits `iCCP`, which a narrow allowlist rejects as `#VALUE!`). Strip profiles in the service where allowlists stay narrow.
- **When dropping a format or option on one wire side, grep the other repo.**
- **Document worst-case measured decode times in the README** per format with input size (e.g. 1.1 KB arithmetic-coded progressive JPEG at 4096 x 4096: ~1 s; 12.5 MB 1 x 1 PNG inflating/dropping 12.9 GiB: ~0.9 s).
- **Test or weaken** any comment claiming a check "changes no result".
- **Trace cross-module error-path claims** ("retried", "transient", "refused") to where vcl or the library actually catches, not just the add-in's `catch`.
- **Shared-code decoder limits** (`png_set_chunk_malloc_max` in vcl) ship separately; don't block the add-in on them.
- **Reserve "refused before decode"** in messages and README for pre-check refusals only; state decoded-then-refused inputs accurately.

## Feeding a foreign importer

List these from the importer's source in the plan:

- **Amplification:** small inputs causing large allocations or loops.
- **Drop rules at four levels** (element allowlists alone still lose content):
  - *element*: unknown elements/subtrees dropped silently;
  - *attribute*: attributes switching code paths;
  - *structure*: rearranged identical elements changing meaning;
  - *content*: text re-read as target syntax, or target-format annotations replacing the whole formula.
- **Failure modes:** what throws and from which phase. Use the importer's lowest depth bound and catch `std::exception`.
- **Success report:** verify the result is non-empty before dropping fallback text.
- **Retained state:** loaded documents kept per object count as bounds.
- **Limits:** test every exposed limit at limit and limit + 1.

**Probe the stock importer in round 0** with real samples covering each important producer's shapes; load in system LibreOffice and read back the result. Turn those samples into tests ([CEHR-TESTING.md](CEHR-TESTING.md#a-test-counts-only-if-it-can-fail)).

**Handling importer weaknesses:** fix the importer separately ([CEHR-PLANNING.md](CEHR-PLANNING.md#planning-a-feature), item 14). In the plan, choose per weakness to *normalise* (rewrite safely), *refuse* (keep text until fixed), or *state* in `Limitations:` with measured cost.

"Pre-existing" does not lower severity when the new entry exposes it to common input: a crash or silently wrong formula from a web page blocks the entry.
