> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# Decoders and foreign importers

## Bytes handed to a decoder

A pre-check that reads a header and trusts it is only as good as the agreement between the header reader and the decoder. Before accepting a format, read the vcl reader and the bundled library's limits, and fill in this table in the plan:

| Question, per accepted format | Example of the miss |
|---|---|
| Does the size detector read the same bytes the decoder uses for its allocation? | PNG: the detector reads fixed offsets and the decoder takes a chunk before IHDR. GIF: the detector reads the logical screen and the decoder allocates each frame's own size |
| Can the file make the decoder decode something else? | SVG `data:` images in any format; PNG `msOG` (an embedded GIF); a BMP trailer that starts an animation reader |
| What does the decoder store or allocate per item, whatever the pixel size? | PNG zTXt, iTXt and iCCP (8 MB each, about 1,000 allowed); APNG fcTL and fdAT chunks stored even with no acTL |
| What does it loop over, and is any step worse than linear? | GIF frames (800,000 one-pixel frames); a sorted insert per fdAT chunk (quadratic) |
| What does it do with truncated or corrupt data? | PNG, JPEG and GIF keep a partial image and report success. A JPEG that hits vcl's 100-scan limit, or has only a header, comes back as a black image of the declared size, so "bounded by 100 scans" is not a refusal |
| Does another detector claim the bytes first? | A WebP whose first 8 KiB contain `<svg` is detected as SVG |
| What are the library's compiled limits, and does vcl set any? | libpng `USER_CHUNK_MALLOC_MAX` and `USER_CHUNK_CACHE_MAX`; vcl sets none |
| What bounds the CPU time, and is the bound ours or inherited? | JPEG: only vcl's 100-scan limit bounds a progressive file at 16 Mpx |
| Where does an allocation failure go? | vcl catches `std::bad_alloc` for the bitmap and reports a plain decode failure, so bitmap out-of-memory is not retried |
| Does a later re-decode use the same format? | Swap-in goes through `GfxLink::LoadNative` with the link's own type, so it does; check it for any new path |
| Does the decoder re-parse its header on each incremental feed? | vcl feeds libwebp 4096 bytes at a time and libwebp restarts the VP8L header on every append: quadratic (11.5 MiB takes 45 s) |
| Does the decoder keep inflating or decompressing after the image is complete? | GIF LZW: `bOverreadBlock` is cleared after each block, so a 12 MiB GIF with one 64x64 frame decompresses and drops 30 GiB. PNG IDAT after the last row is inflated and dropped |
| What does it allocate per header field, not per pixel? | WebP prefix groups: 65,536 groups x 5,004 codes = 1.3 GiB from 295 KiB |
| Does the format detector itself scan the whole file before our bound runs? | `Detect(true)` calls `IsGIFAnimated`, which walks every frame |

Rules that follow:

- **Allowlist.** The pre-check walks the container and accepts only the structure it names (for PNG: IHDR first with length 13, then a fixed set of chunk types, each with a count or size bound, then IEND). Everything else is refused. Refusing slightly more than the decoder would is the right side to err on.
- **Three bounds, not one**: pixels, items (frames, chunks) and bytes before decode. Each is a named constant, tested at 0, 1 and limit + 1.
- **The post-decode check stays** as a backstop, and its comment says which inputs only it catches, or that it catches none.
- **Probe the library** for any claim about what it accepts ([CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build)), and for the decode time of the worst accepted input of each format. An inherited bound (a vcl or library limit the pre-check relies on) is named in the code comment and the README. Inflating or decompressing data after the image is complete and dropping it (PNG IDAT, GIF LZW) is one class of inherited bound.
- **A format whose bound cannot be read from a short header walk is not accepted.** WebP (prefix groups, header re-parse per feed) and GIF (LZW after the frame, the detector's frame walk) are the examples.
- **Each allowlist row is justified by a writer**: which real producer (matplotlib, Pillow) emits the chunk. A harmless fixed-size chunk that common writers emit (gAMA, sRGB, cHRM) is a decision for the plan, not for a later round.
- **Each producer's real output is run through the allowlist** in round 0, in every mode the producer has: matplotlib's default, and Pillow with and without a colour profile (Pillow writes `iCCP` when the image has one, which a narrow allowlist rejects as `#VALUE!`). Where the allowlist stays narrow, the producer is changed to fit it (strip the profile in the service).
- **When a format or option is dropped on one side of the wire, grep the other repo.**
- **The measured decode time of the worst accepted input is in the README**, per format, with the size of the input (a 1.1 KB arithmetic-coded progressive JPEG at 4096 x 4096 takes about 1 s; a 12.5 MB PNG of 1 x 1 pixels inflates and drops 12.9 GiB in about 0.9 s). State them explicitly so they are a documented decision.
- **A comment that says a check "changes no result" is tested or weakened.**
- **A sentence about another module's error path is traced to where that module catches.** "Retried", "transient" and "refused" are claims about code in vcl or a library, not about the add-in's own `catch`.
- **A decoder limit that belongs in shared code** (`png_set_chunk_malloc_max` in vcl) is its own change; the add-in does not wait for it.
- **The message and README say "refused before decode" only for what the pre-check refuses.** Anything decoded and then refused is described that way.

## Feeding a foreign importer

When a change hands untrusted markup to an existing importer, the importer was written for its own files and the change adds a new way in. The plan lists, from the importer's source:

- **its amplification**: where a small input makes a large allocation or loop;
- **its drop rules, at four levels, not one**. An allowlist of element names can match the importer's tables and still lose content:
  - *element*: unknown elements and their subtrees are dropped silently;
  - *attribute*: an attribute can change which code path an element takes;
  - *structure*: the same elements in another arrangement can mean something else;
  - *content*: text can be re-read as the target's own syntax, and an annotation in the target's own format can replace the whole formula;
- **its failure modes**: what it throws, and from which phase. The entry's depth bound is the importer's lowest one, and the call is wrapped for `std::exception`;
- **its success report**: whether "loaded" means "read something". Check the result is not empty before dropping the fallback text;
- **what stays alive**: a loaded document kept per object is a bound like any other;
- **its limits**: every limit the new entry exposes gets a test at limit and limit + 1.

**Probe the stock importer with real producer output in round 0.** Collect one sample each from the producers that matter, covering the shapes those producers actually emit. Load each in the system LibreOffice and read back the result. This is the importer equivalent of the library probe in [CEHR-TESTING.md](CEHR-TESTING.md#jenkins-is-the-build). The samples then become the tests ([CEHR-TESTING.md](CEHR-TESTING.md#a-test-counts-only-if-it-can-fail)).

**What to do with an importer weakness.** The importer's own fix is a separate change ([CEHR-PLANNING.md](CEHR-PLANNING.md#planning-a-feature), item 14). The new entry still has to choose, per weakness, in the plan:

- *normalise* where a rewrite makes the input safe;
- *refuse* (keep the text) where it cannot, until the importer is fixed;
- *state* it in `Limitations:` with the measured cost where neither is wanted.

"Pre-existing" does not lower the severity when the new entry is what makes common input reach it: a crash or a silently wrong formula from a web page is a blocker for the entry, whoever wrote the importer.
