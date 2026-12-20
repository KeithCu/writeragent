> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# More than one renderer

A cell is drawn by `ScOutputData` (window, tiles, print, PDF, `DrawToDev`), by `CellPrimitiveBuilder` (primitive tiles and vector content) and by the browser's vector client. Each visual rule gets a row in the plan and a cell per renderer, with the `file:line` that implements it:

- the rectangle, and which pixel holds the grid line and the border;
- the fit rule (one shared helper, not two copies);
- z-order against background, borders, sparklines, text, marks;
- each hide condition (Show Formula, protection, Hide when printing, the cell being edited, a data bar or icon set with "show value" off, a conditional format that hides the value, `bEmptyCellText`). All renderers call one shared predicate; Shared helpers go where the shared ones already are (`CellTextFit.hxx`), not in one renderer's header;
- anything drawn by more than one block or tile (a merged range across a block boundary): drawn once or clipped per block, with a test that uses a half-transparent image, since an opaque one hides a double draw;
- what each paint costs for one large image: a direct `Graphic::Draw` rescales the full bitmap for every tile it touches;
- wrappers and clips (a tagged-PDF element, a pushed clip region) are opened when the first item is found, not once per call in every document;
- right-to-left: who mirrors, the engine or the client, for a bitmap and for a decomposed vector graphic;
- a merged range: origin out of view, origin in another block, hidden rows and columns inside it;
- cost per paint: no loop over the rows of a merge or the cells of a sheet ([invariant 12](collabora-engine-house-rules.md#2-invariants));
- repaint trigger versus drawn extent: a merged image draws from any cell of its range, but `FindChanged` only looks at the formula cells in the scan, so a change is missed when the origin is outside the scanned rows or columns. Vector content has the same gap in another form: a result change marks only the origin row dirty, so when that row is hidden the partial rebuild skips the visible rows of the merge and the browser loses the image (and merged text) while tiles keep it. For each renderer, name what is marked dirty and what is redrawn, with the origin hidden, filtered and out of view.

Every z-order comment names the renderer it describes: window and tiles put the image under the text, the builder, browser and print over it. Do not write "as in" another renderer.

A change to the order or geometry of something every document draws (formula marks, error marks, sparklines) is a shared change ([CEHR-CODING.md](CEHR-CODING.md#house-style)): move only what the feature needs, and give it its own test without the feature.
