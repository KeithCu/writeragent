> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# More than one renderer

Cells render via `ScOutputData` (window, tiles, print, PDF, `DrawToDev`), `CellPrimitiveBuilder` (primitive tiles, vector content), and the browser vector client. Give each visual rule a plan row and one column per renderer with its `file:line`:

- Rectangle, and which pixel holds grid line and border.
- Fit rule (one shared helper, not two copies).
- Z-order vs. background, borders, sparklines, text, and marks.
- Hide conditions: Show Formula, protection, Hide when printing, cell being edited, data bar/icon set with "show value" off, value-hiding conditional format, `bEmptyCellText`. Call one shared predicate placed beside existing shared helpers (`CellTextFit.hxx`).
- Multi-block/tile draws (merged range across a block boundary): draw once or clip per block; test with a half-transparent image (opaque hides double draws).
- Cost per paint for large images: direct `Graphic::Draw` rescales the full bitmap per touched tile.
- Wrappers/clips (tagged-PDF element, pushed clip region): open on first matching item, not unconditionally in every document.
- Right-to-left: name whether engine or client mirrors bitmaps and decomposed vector graphics.
- Merged ranges: origin out of view, origin in another block, hidden rows/columns inside.
- Paint cost: no loop over merge rows or sheet cells ([invariant 12](collabora-engine-house-rules.md#2-invariants)).
- Repaint trigger vs. drawn extent: merged images draw from any cell in the range, yet `FindChanged` scans only formula cells, missing changes when the origin is outside scanned rows/columns. Vector content marks only the origin row dirty, so when hidden, partial rebuild skips visible merge rows and the browser loses the image/merged text while tiles keep it. Name what is marked dirty and redrawn per renderer for hidden, filtered, and out-of-view origins.

Name the renderer in every z-order comment (window/tiles draw images under text; builder/browser/print over text). Never write "as in" another renderer.

Order/geometry changes to all-document items (formula marks, error marks, sparklines) are separate shared changes ([CEHR-CODING.md](CEHR-CODING.md#house-style)): move only what the feature needs and add a non-feature test.
