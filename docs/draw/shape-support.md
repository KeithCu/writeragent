# LibreOffice UNO Shape Support

LibreOffice provides a comprehensive and flexible API for drawing shapes through the `com.sun.star.drawing` module. This document outlines the different shape types available in the UNO API and how they are exposed to the AI assistant.

## Base Shapes
The most common and simple shapes are implemented as direct UNO classes. These include:
- `com.sun.star.drawing.RectangleShape` (available by full UNO name; the `rectangle` alias creates a `CustomShape`)
- `com.sun.star.drawing.EllipseShape` (available by full UNO name; the `ellipse` alias creates a `CustomShape`)
- `com.sun.star.drawing.TextShape`
- `com.sun.star.drawing.LineShape` — an axis-aligned line has a zero width (vertical) or a zero height (horizontal). `shape_upsert` with `shape_type` `line` accepts that box and also accepts negative `width`/`height` spans (preserving start→end direction via `PolyPolygon`). On `action="edit"` with `width` or `height`, `x`, `y`, `width`, and `height` describe the unsigned box reported by `shape_get_tree` while keeping the corner the line starts from; a negative `width` or `height` flips that axis left/up. Other shapes need both sides positive (non-line shapes normalize negative spans to top-left + positive size), except `ConnectorShape`, which also accepts one zero side. Both sides zero is always rejected (`DRAW_INVALID_SIZE`).
- `com.sun.star.drawing.ConnectorShape` — accepts one zero side (horizontal or vertical) as well as negative `width`/`height` spans (normalized to a non-negative box before creation; direction is set via `StartPosition`/`EndPosition`). Both sides zero is rejected (`DRAW_INVALID_SIZE`). In Writer, creation writes the size first and the position last, because `setSize` can shift an upright connector whose layout is still pending.

These shapes are straightforward to instantiate and configure. They have dedicated properties for styling (e.g., `FillColor`, `LineColor`).

## Custom Shapes (The Gallery of Shapes)
For more complex standard shapes like stars, smileys, arrows, and notably **octagons**, LibreOffice uses `com.sun.star.drawing.CustomShape`.

Instead of having a unique UNO class for every single geometric possibility (e.g., no `OctagonShape`), a `CustomShape` acts as a container whose geometry is defined by its properties.

To create one of these specific shapes:
1. Instantiate `com.sun.star.drawing.CustomShape`.
2. Set `CustomShapeEngine` to `com.sun.star.drawing.EnhancedCustomShapeEngine` and configure `CustomShapeGeometry` **before** `page.add`. This property accepts a sequence of `com.sun.star.beans.PropertyValue`.
3. Set a `PropertyValue` with `Name="Type"` and `Value="<shape_name>"`.
4. Add the shape to the drawing page, then set `CustomShapeGeometry` (`Type`) again after `page.add`. The pre-add write (`SvxShape::setPropertyValue` buffers `Type` in `maUrsAnys`, `svx/source/unodraw/unoshape.cxx:566`) ensures the inserted `SdrObjCustomShape` already has that `Type` instead of swapping a live default `SdrRectObj` (which can abort in `SfxItemPool::unregisterNameOrIndex`); the post-add write (`SvxCustomShape::setPropertyValue` → `MergeDefaultAttributes()`, `svx/source/unodraw/unoshap2.cxx:1733-1749`) expands the preset geometry (`ViewBox`, `Path`, `Equations`, `Handles`) so the shape paints across Writer, Calc, Draw, and Impress.

Writer-only: set `AnchorType=AT_PAGE` before add (already inside `create_shape`). Fill/line properties stay after add.

Commonly supported `<shape_name>` values include:
- `octagon`
- `star5` (5-pointed star)
- `smiley`
- `heart`
- `cloud`
- `sun`
- `moon`
- `up-arrow`
- `diamond`
- `flowchart-process`

By leveraging `CustomShape`, the AI assistant can draw a vast array of geometric figures and symbols without needing to specify complex paths.

## Arbitrary Polygons and Paths (Advanced API)
For truly arbitrary shapes that don't fit into the predefined custom shape types, LibreOffice provides:
- `com.sun.star.drawing.PolyPolygonShape`: A shape defined by an array of arrays of points (allowing for holes).
- `com.sun.star.drawing.PolyLineShape`: A line defined by multiple points.
- `com.sun.star.drawing.PolyPolygonPathShape`: Similar to PolyPolygon but using bezier paths.
- `com.sun.star.drawing.PolyLinePathShape`: A multi-segment bezier line.

These require specifying the `Polygon` or `PolyPolygon` properties, which expect an array of `com.sun.star.awt.Point` structures. *(Supported in `shape_upsert` via `shape_type='polygon'`—or explicit `PolyPolygonShape` / `PolyLineShape`—with `points: [[x, y], ...]`; see [Polygons and Presets](#polygons-and-presets)).*

## WriterAgent Shape Implementation
The `shape_upsert` tool unifies the simple and CustomShape UNO APIs into a single interface. Its results carry `action` (`"create"` or `"edit"`) and the read-back `name` (`""` when unnamed), while `shape_connect`, `shape_group`, and `shape_delete` results carry the resolved `page` index. `shape_connect` and `shape_create_diagram` connections accept `line_start` and `line_end` (`"arrow"` or `"none"`) like `shape_upsert`, as well as `start_side` and `end_side` (`top`, `right`, `bottom`, `left`, written as `StartGluePointIndex`/`EndGluePointIndex` 0–3; omitted means LibreOffice picks the side; opposite sides such as `bottom`/`top` also set the connector's four `EdgeNode*Dist` spacings to 0 so a narrow gap does not make it loop around a box). `shape_get_tree` reports `start_side` and `end_side` on connectors whose ends use one of those four glue points and omits them for auto-routed ends. `shape_connect` also accepts `LineStyle` (`SOLID` or `DASH`); `shape_create_diagram` connections do not. In Writer, `shape_connect` and `shape_create_diagram` finalize each connector as `AT_PAGE` with `PAGE_FRAME` orientation and sync its `PolyPolygonBezier` track and frame-format position (so `SdrEdgeObj`'s logic rect matches its routed bounds for live display, `.odt`, and `.docx`), and moving a connected shape—or a group containing it—via `shape_upsert`, `shape_upsert_many`, `shape_align`, or `shape_distribute` re-syncs attached connectors. When such an edit leaves a standard Writer connector (including one the user drew) running straight up or down, its `EdgeKind` becomes `LINE` (same look, one Undo step with the edit), because LibreOffice's `.docx` export turns any other kind by 90°/270° (`ShapeExport::WriteConnectorShape` in `oox/source/export/shapes.cxx`) and `DocxSdrExport::writeDMLDrawing` (`sw/source/filter/ww8/docxsdrexport.cxx`) does not turn `<wp:extent>` or the position to match. A later move leaves it a straight slanted `LINE`. Limits: upright `CURVE` and `LINES` connectors keep their kind and still come back turned from `.docx`; a bent connector whose first segment is vertical (L or Z route) keeps its kind and still comes back turned when LibreOffice reopens its own `.docx` (a `top` or `bottom` `start_side`/`end_side` can produce such a route where the automatic one survives); live display and `.odt` are unaffected.

When `shape_upsert` or `shape_connect` cannot apply a requested property to a shape (such as `text`, `gradient`, `transparency`, `line_width`, `line_style`, `line_transparency`, or `rotation_angle`), it names the property in `warnings`; `text: ""` on a shape without text stays quiet. A `text` failure on a slide table points to `table_set_cell`, and a failure on a group points to editing the shapes inside it by their own `index` (such as `2.0`) or `name`.

When the user requests a `shape_type`:
1. **Base Aliases**: `text`, `line`, and `connector` map to the corresponding base UNO shape (`TextShape`, `LineShape`, `ConnectorShape`). Outside Writer, a new text box gets the requested height, but at least one line (`SdrTextObj::AdaptTextMinSize`, `svx/source/svdraw/svdotext.cxx:460`). With `text`, it stays that size (with `TextFitToSize=AUTOFIT` unless `font_size` is given); without `text`, it can still grow, and a text-only `edit` leaves `TextAutoGrowHeight` on.
2. **UNO Classes**: If it matches a specific UNO class name, it instantiates that class directly.
3. **Custom Shapes**: If it's none of the above (including `"rectangle"`, `"ellipse"`, `"round-rectangle"`, `"octagon"`, or `"smiley"`), the tool instantiates a `CustomShape` and applies the requested string to the `Type` geometry property. Empty custom shapes are created with autogrow off (`TextAutoGrowHeight=False`, `TextAutoGrowWidth=False`) so later text writes do not resize the box.

The tool's JSON schema summarizes CustomShape types **by category** (with a few examples each); the full set is defined by LibreOffice (see `svx/source/customshapes/EnhancedCustomShapeTypeNames.cxx` in LibreOffice core). Any valid type string from that catalog can be passed as `shape_type`.

### Writer Header and Footer Shape Copies
In Writer, a shape anchored in a header or footer appears once per page on `SwFmDrawPage`; every slot before the real master object is a `SwDrawVirtObj` layout copy (`SwDrawVirtObj::AddToDrawingPage`, `sw/source/core/draw/dcontact.cxx:2374-2438`), and repeated fly `FrameShape`s return the same UNO object at each slot. Writing `PolyPolygon` on a `SwDrawVirtObj` crashes LibreOffice (`SvxShapePolyPolygon::SetPolygon` casts it to `SdrPathObj`, `svx/source/unodraw/unoshap2.cxx:1155-1161`), and `dispose()`/`setString()` on copies do not persist.

`plugin/doc/text_helpers.py` (`resolve_writer_shape`, `writer_layout_master`) is the single owner that maps a layout copy to its master; `plugin/draw/tree.py` (`iter_children`, `find_shape_on_page`) uses that mapping. Identification uses anchor text content enumeration (`FrameClientToXTextContent` → `SwDrawContact::GetMaster()`, `sw/source/core/unocore/unoobj2.cxx:1835-1850`, `sw/source/core/draw/dcontact.cxx:422-424`):
- A slot is treated as a copy only when the anchor text does not list that object but does list one with the same name and shape type; a shape the walk misses stays listed and editable. The walk descends into content controls, in-content metadata and metadata fields, whose portions are nested inside one outer portion (`sw/source/core/unocore/unoportenum.cxx:784-846`).
- Every shape lookup (by index, dotted group path, or name) across edit, delete, group, ungroup, connect, align, and distribute resolves any copy slot to its real master shape.
- `selected_graphic_object` and `graphic_objects_in_selection` (`plugin/doc/visual_helpers.py`) map a selected layout copy to its master through `writer_layout_master` (`plugin/doc/text_helpers.py`) before image export; `graphic_objects_in_selection` deduplicates repeated references to the same underlying object (`uno_same`) while keeping distinct pictures even when they share a name or image bytes. Reading `Graphic` on a `SwDrawVirtObj` copy crashes LibreOffice (`SvxGraphicObject::getPropertyValueImpl` casts it to `SdrGrafObj`, `svx/source/unodraw/unoshap2.cxx:1487`).
- Names repeated only across per-page copies of one shape are not ambiguous; distinct shapes sharing a name still report ambiguity with their master indices.
- `shape_get_summary`, `shape_count`, and `page_get_objects` report each real shape once at its working master index and tag header/footer shapes with `"location": "header"` or `"footer"` (via `WriterHeaderFooterLookup` in `plugin/writer/match_location.py`); `page_get_objects` includes the shape on every page whose active page-style header or footer contains it.

New shapes created by `shape_upsert` (and the nodes of `shape_create_diagram`, returned as `nodes[].name`; its `connections[]` entries carry only `index`), `shape_connect`, `shape_group`, `table_insert` (Draw/Impress), and `math_insert` always carry a page-unique `Name` (`Shape<n>` when omitted on Draw, Impress, and Calc; Writer's `SwFmDrawPage::add` already assigns one) and return it as `name`. Explicit duplicate `name` values on create or index-addressed rename are rejected (`INVALID_PARAM`). When `shape_upsert` (edit by `name`), `shape_delete`, `shape_connect`, `shape_group`, `shape_align`, or `shape_distribute` gets a Name that is not on the page or sheet, the error carries `details.available` (up to 40 shape Names on that page, group children included), `hint`, and `similar`.

### Text styling and box options

`shape_upsert` exposes six optional text and box parameters:

- `bold` / `italic`: forwarded to `apply_character_properties` (`CharWeight` 150.0 / 100.0 and `CharPosture` `FontSlant.ITALIC` / `NONE`).
- `h_align` (`left`, `center`, `right`, `justify`): sets `TextHorizontalAdjust=BLOCK` and then `ParaAdjust` via `para_adjust_to_uno`. Setting `BLOCK` is required so the text area spans the shape width and `ParaAdjust` aligns against the shape edges; raw or existing `RectangleShape` and `EllipseShape` primitives default to `TextHorizontalAdjust=CENTER`, which centres the text block at its own width and ignores left/right `ParaAdjust`. Custom shapes (including `rectangle` and `ellipse`) made by `shape_upsert` default to `center`, and `set_shape_string` (used by `shape_upsert`, `shape_fill_fields`, and `placeholder_set_text`) re-applies any direct `ParaAdjust` on the shape when writing text into a previously empty shape so the new paragraph inherits it.
- `v_align` (`top`, `center`, `bottom`): sets `TextVerticalAdjust` (`TOP`, `CENTER`, `BOTTOM`). Custom shapes (including `rectangle` and `ellipse`) made by `shape_upsert` default to `center` (same as `RectangleShape` and `EllipseShape`); `TextShape` remains top-left (`TextHorizontalAdjust=BLOCK`, `TextVerticalAdjust=TOP`).
- `wrap_text`: sets `TextWordWrap`. Custom shapes (including `rectangle` and `ellipse`) wrap by default in all four apps because `shape_upsert` sets it (LibreOffice's own default is off in Writer and Calc, `svx/source/svdraw/svdmodel.cxx:185`, and on in Draw and Impress, `sd/source/core/drawdoc4.cxx:270`); `TextShape` always wraps; raw or existing `RectangleShape` and `EllipseShape` primitives never wrap at a fixed `font_size` (they only wrap under the default `TextFitToSize=AUTOFIT`).
- `corner_radius`: sets `CornerRadius` in `1/100 mm` on primitive shapes (`RectangleShape`, plus text, circle, connector, and caption maps), or maps `rectangle` / `round-rectangle` custom shapes to the `round-rectangle` preset's `AdjustmentValues` (`round(21600 * radius / min(width, height))`, clamped to `10800`; `0` switches back to `rectangle` with square corners). Because the adjustment is relative to the shorter side, a later resize scales the corner radius until `corner_radius` is passed again. On other `CustomShape` presets (such as `ellipse`) it fails because `CustomShape` has no `CornerRadius` and is reported as a `corner_radius` warning.

`shape_upsert` (action `"edit"`) refuses a changed `x` on a page-level `AS_CHARACTER` shape (`INVALID_PARAM`), and also refuses a negative `width` on a non-line inline shape (`INVALID_PARAM`, parameter `width`); `y` alone sets the vertical offset from the baseline, and group children can still move in `x`. `shape_align` (`left`, `center_horizontal`, `right`) and `shape_distribute` (`horizontal`) refuse page-level inline shapes before moving anything, while vertical alignment still works.

### Reading shape text

`shape_text` and `shape_has_text` in `plugin/draw/bridge.py` are the single owner for reading and checking Draw/Impress shape text. PyUNO resolves `hasattr(shape, "getString")` from the shape's `XTypeProvider::getTypes()` (`pyuno/source/module/pyuno.cxx` `PyUNO_getattr` → `hasMethod`), so the check depends only on the shape type and never raises; `GroupShape`, `TableShape`, the notes-page `PageShape`, and Draw/Impress/Writer `ControlShape`s (`SvxShapeControl::getTypes`, `svx/source/unodraw/unoshap2.cxx:509`; `SwXShape::getTypes`, `sw/source/core/unocore/unodraw.cxx:1015`) expose no `XTextRange` interface (`shape_has_text` returns `False` and `shape_text` returns `None`). In Calc, `ScShapeObj` adds `XText` for any `SvxShapeText` aggregate, controls included (`sc/source/ui/unoobj/shapeuno.cxx:108,1375`). On a closed document, `SvxUnoTextRangeBase::getString` (`editeng/source/uno/unotext.cxx`) returns `""`, while a bridge `DisposedException` propagates as `DocumentDisposedError`.

## Grouping

`shape_group` (`GroupShapes` in `plugin/draw/shapes.py`, shared across Writer, Calc, Draw, and Impress) passes a temporary `com.sun.star.drawing.ShapeCollection` to `XDrawPage.group`. That service is the global implementation `com.sun.star.drawing.SvxShapeCollection`. Create it with the component-context service manager (`createInstanceWithContext`). Document `createInstance` does not provide it: Writer and Draw raise `ServiceNotRegisteredException`, and Calc returns None.

Writer shapes must not use an as-character anchor (`XShapeGrouper` rejects those). `shape_upsert` sets `AnchorType=AT_PAGE` before `page.add`, which grouping accepts, and `shape_group` sets `PAGE_FRAME` orientation on an `AT_PAGE` group so `.docx` export keeps its paper-relative position.

In Writer a group has one anchor, so `shape_group` requires all members to be in the body, or all in the same header or footer (`WriterHeaderFooterLookup`, the source of `shape_get_summary`'s `location`). Mixed places are refused (`INVALID_PARAM`) before anything changes, and the error names each shape and its place.

In Writer, `shape_group` and `shape_ungroup` refuse (`INVALID_PARAM`) when a shape involved is, or holds at any depth, a Word text box (`TextBox=True`). LibreOffice's undo step for grouping or ungrouping keeps the old shape formats, which still list the box's hidden text frame, and dropping the step deletes a frame the document still uses. LibreOffice then crashes, closing every open document, when the undo list is next emptied or the document closed. `shape_delete` is not affected. Move, align or edit such shapes one by one.

They also refuse (`INVALID_PARAM`) when an `AT_PARAGRAPH` or `AT_CHARACTER` shape is not connected to an anchor frame — either the anchor's `PageStyleName` is empty (`GetCurPageStyle`, `sw/source/core/unocore/unocrsrhelper.cxx`, such as in an unused page style's header or footer or an unshown left/right/first region), or the shape is on an `Invisible*` layer with a `Delete` redline covering its anchor while tracked changes are hidden (`IsAnchoredObjShown`, `sw/source/core/layout/frmtool.cxx:1347`). `SwFmDrawPage::group` and `SwFmDrawPage::ungroup` (`sw/source/core/unocore/unodraw.cxx`) both call `SwDoc::ChgAnchor` (`sw/source/core/doc/docfly.cxx:805`), which dereferences a null anchor frame and aborts LibreOffice. For `shape_group`, only the lowest member LibreOffice can mark (hidden shapes are skipped; `SdrPageView::IsObjMarkable`, `svx/source/svdraw/svdpagv.cxx:687`) is checked because `SwDoc::GroupSelection` (`sw/source/core/doc/docdraw.cxx`) gives the group the anchor of `GetMark(0)`. Show the anchor text first (show tracked changes, unfold the heading, or use the header or footer's page style).

`shape_group` returns the group's real page `index` (its topmost member's slot), read from `ZOrder`. Each shape may be passed once, whether by index or by Name; `shape_align` and `shape_distribute` enforce the same duplicate check. `FrameShape` members (Writer text frames, inline pictures, and embedded objects) are rejected before grouping (`INVALID_PARAM`), and `shape_group` reports the actual `group.getCount()` with a warning if hidden shapes or locked-layer shapes were left out. `shape_delete` in Writer refuses a group member that is or holds a text box (`TEXT_BOX_IN_GROUP`); deleting the whole group disposes its boxes' hidden frames and removes the group in one undo step. Deleting one group member records no undo step in any app, so the result always carries a `warning` saying so.

## Edit Selection (Draw and Impress)

Extend Selection and Edit Selection (menu, hamburger, and rewrite slash presets) stream LLM output into the selected text shape(s). A partial in-shape text highlight still rewrites the **whole** shape string (`setString` replaces all text). Character formatting inside the shape is dropped on write. Groups are descended in index order (children only); table shapes are skipped (cells are not read). Several selected shapes queue one stream task each, capped at 250 shapes, under one compound undo step for `/undo`. With no qualifying text target, the user is asked to select a text shape (with an extra note when only a table was selected). An empty slide selection does not fall back to rewriting the whole slide.

## Shared Visual Helpers
Cross-document visual-object mechanics live in `plugin/doc/visual_helpers.py`. Writer, Calc, Draw, and Impress tools reuse that module for safe UNO property access, document-kind detection, active draw-page lookup (including Writer `getDrawPage` for forms/shapes), graphic-object selection/listing, common `1/100 mm` unit conversions, and Char* property batching (`apply_character_properties`). Pure-Python colour parsing (`parse_color_to_uno_int`) and manipulation (`lerp`, `ramp`, `shade`, `hsl`) live in `plugin/framework/color.py` (exposed in scripts as `wa.color`). App-specific behavior still belongs in the app modules, especially Writer text-cursor image insertion and Writer page-anchored shape quirks.

## Coordinates, `origin`, and `bbox`
All coordinates and sizes are in **1/100 mm** (`1000` = 1 cm).
- **Writer** defaults to `origin='margin'`: `(0, 0)` is the top-left of the printable area inside the page margins (`HoriOrientRelation`/`VertOrientRelation = PAGE_PRINT_AREA`). Pass `origin='page'` on create to measure from the paper corner (`PAGE_FRAME`).
- **Draw, Impress, and Calc** always measure from the paper corner (`origin='page'`). Passing `origin='margin'` outside Writer is rejected (`INVALID_PARAM`).
- For rotated box shapes, `shape_get_summary`, `shape_get_tree` (`geometry`), Writer `page_get_objects` (`geometry`), and the Writer chat snapshot (`pos`) report the **unrotated box** (`x, y, width, height`), with `rotation_angle` (degrees, counter-clockwise about the box centre) included in the shape and page-object tools. A turn about a non-centre `rotation_origin` reads back as the equivalent box turned about its centre. Shapes in `SNAP_RECT_SHAPES` (groups, lines, polygons, beziers, freehand, connectors, measures) and page-level `AS_CHARACTER` shapes report their outline `Position`/`Size` with no `rotation_angle`.
- Editing `x`, `y`, `width`, or `height` on a rotated or flipped box shape moves or resizes the unrotated box (keeping the unrotated top-left fixed when resizing in Writer, Draw, Impress, and Calc).
- `shape_upsert` (create/edit) and `shape_get_summary` include `bbox: {x, y, width, height}` when readable—the painted bounding box after rotation, in the same coordinate frame as `x` and `y` (Writer subtracts `FrameRect.TL - getPosition()`, which accounts for page offset and `DOCUMENTBORDER`). `bbox` is omitted for Writer frames/pictures, empty geometry, or 0×0 bounds. An inline (`AS_CHARACTER`) Writer shape's `bbox.x` follows `getPosition().X == 0`, so it is not a page position. Because LibreOffice's `SdrObject::RecalcBoundRect` rounds primitive bounds with `floor`/`ceil` and inclusive `tools::Rectangle` widths in internal units (see `shape_bbox` in `plugin/draw/tree.py`), `bbox` can slightly exceed the set size even when `line_style='none'`. Shared vertices between adjacent polygons coincide exactly, while the `x`, `y`, `width`, and `height` reported in Writer still round to integer twips (±1 in 1/100 mm).
- `page_get_info` returns paper size, margins, and `printable` in the requested `origin` frame (Writer reads the page style at the cursor, whereas `shape_upsert` anchors to page 1; these differ only in mixed-style documents). Passing `fit_width` and `fit_height` adds `fit: {x, y, width, height, scale}`, the largest box of that aspect ratio inside `printable`.
- `wa.help('shape')`, `wa.help('page')`, their methods, and the top-level `wa.help()` listing begin with the live canvas line for the script's target document (paper, margins, printable area); when that line can't be read, namespace help ends with a pointer to `wa.page.get_info()`.

## Rotation
`rotation_angle` is in degrees, **counter-clockwise** on screen, about `rotation_origin` (matching `RotationDescriptor.idl`).
- `rotation_origin` accepts `'center'` (default), `'top_left'` (the shape's own top-left corner), or `[x, y]` in the same coordinates as `x` and `y`, on both create and edit.
- Both **Writer** and **Draw/Impress** turn about the box centre (or the requested `rotation_origin`).
- Flipped `CustomShape` presets store a mirrored `RotateAngle` in LibreOffice (`36000 - a` for `flip_h`, `18000 - a` for `flip_v`), so non-centre `rotation_origin` is refused on flipped presets. Undo and Redo of a shape edit restore both the angle and the place of a flipped preset. Writer ignores x for character-anchored shapes (`SwXShape::GetAttrPosition`), so non-centre `rotation_origin` is also refused on page-level `AS_CHARACTER` shapes.

## Polygons and Presets
- `shape_type='triangle'` is an alias for `isosceles-triangle`.
- Unknown `CustomShape` preset names (with empty `Path`/`ViewBox`) are removed and rejected with `INVALID_PARAM` instead of leaving an invisible shape.
- `shape_type='polygon'` (and explicit `PolyPolygonShape`/`PolyLineShape`) requires `points: [[x, y], ...]` and must not pass `x`/`y`/`width`/`height`. `closed=True` (default, ≥3 points) creates a `PolyPolygonShape`; `closed=False` (≥2 points) creates a `PolyLineShape`. `points` is also accepted on edit for polygon and line shapes.

## Z-order
Pass `z='front'`, `z='back'`, or a 0-based integer slot to `shape_upsert` (create or edit) to set `ZOrder` among siblings in the parent list. Values past the end clamp to the front, and other siblings shift accordingly. In Writer, integer slots count hidden text-box frames (the returned `index` does not); `'front'` and `'back'` always work.

## Groups, `match`, and `ungroup`
- `shape_get_summary(match=..., fields=..., top_level_only=...)` filters rows at every depth with a case-sensitive `fnmatch` glob on `Name`, keeps only the requested keys (`index` is always kept), and when `top_level_only=True` omits group children with dotted indexes. Point-based shapes (`LineShape`, `PolyPolygonShape`, `PolyLineShape`) omit empty `text` rows while keeping non-empty `text`.
- `shape_count(match=...)` counts top-level shapes without `match` (a group counts once), or every matching shape at any depth with `match`.
- `shape_group(indices=..., match=..., name=...)` accepts `match` (top-level shapes) or `indices` and an optional unique `name`. Nested groups work via dotted indices, though DOCX export drops nested group names.
- `shape_ungroup(index=..., name=...)` splits a top-level group back into its shapes and returns their `names`.

## Batch Calls and Undo
- Every object tool call is one Ctrl+Z step, and Redo repeats it. LibreOffice records some of these edits itself; WriterAgent adds entries for the rest (see "Undo entries we add" below).
- A single `shape_upsert` runs inside one `WriterCompoundUndo` step (`WriterAgent: Shape`).
- `shape_upsert_many(shapes=[...])` runs a list of `shape_upsert` items (without `page`) under `lockControllers()` (deferring layout and repaint until unlock; on Writer, reading controller `PageCount` after unlock forces a synchronous `CalcLayout()` before refreshing `bbox` and invalidating once) with one page-wide name cache for explicit names and auto-naming. `WriterCompoundUndo` wraps the batch into one Ctrl+Z in every app. Inserts and edits are recorded in item order, so Undo reverses them last first. If an item fails, shapes created earlier in the batch are removed, together with any edits the batch made to them; edits of shapes that were already on the page remain and are listed in `details.applied_edits`. The removal is recorded in the same step, and a failed batch that edited no such shape leaves no undo step. Because later `z` changes can shift earlier indices, scripts should address shapes by `name`.
- `shape_create_diagram(...)` likewise runs its nodes and connectors under `ControllerLock` and `WriterCompoundUndo` with a shared page-name cache (invalidating Writer once after unlock) and rolls back created nodes and connectors on error or exception (except disposal).
- `shape_delete_many(indices=..., match=...)` deletes deepest-first inside `UndoStepOrRollback` (one Ctrl+Z in both Writer and Draw, except group members which record no undo step). Writer pictures are refused (use `shape_delete`). `shape_group`, `shape_delete_many`, `shape_align`, and `shape_distribute` resolve unique top-level `Name` references to page slots in a single page walk.

### Undo entries we add

LibreOffice records an undo step when a dialog changes an object, but not when a property is set through UNO, and not for a chart's own model. For new objects outside Writer it records at most the Name.

- **New shapes, pictures, charts, formulas and form controls** (Draw, Impress, Calc): the object is built under `UndoLock`, then `compound_undo.add_shape_insert_undo` adds the insert.
- **Property changes** (picture crop, size and graphic; form control place and size; Writer connector spacing): `compound_undo.edit_with_property_undo` remembers the values before (read from the held object) and writes them back when Undo or Redo runs. In Writer only, targets carry an optional finder callable for Undo and Redo: a Writer picture uses the held object while it is still in the document and falls back to lookup by name (across `GraphicObjects` and draw-page pictures) after delete-and-undo; Writer form controls (captured after any rename in the same call) and Writer connectors likewise use the held object while it is on the page and are looked up again only after delete-and-undo. Objects that no longer exist are skipped. Calc, Draw, and Impress keep the held objects because LibreOffice can rename shapes when restoring a deleted sheet or slide.
- **Align and distribute** (`shape_align`, `shape_distribute`): `_layout_on_page` records each moved shape's unrotated box before and after with `add_undo_action` and restores it through `_apply_box` (so flipped custom shapes keep their position on Undo and Redo), using the same Writer finders after delete-and-undo.
- **Field fills** (`shape_fill_fields`, Draw/Impress): runs under `WriterCompoundUndo` so one call (including partial failures) is one undo step; text boxes use `edit_text_with_undo` and control `State`/`Text` writes use `edit_with_property_undo`.
- **Shape edits** (all apps): `_record_shape_edit_undo` in `plugin/draw/shapes.py` also restores rich text, uses the edited shape while it is on the page, and looks it up again by name or address only after delete-and-undo. Geometry is written as angle, points, size and position (writing the angle turns the points, so it goes first), because writing `Transformation` back re-routes no connector and leaves a Writer shape's anchor offsets where they were. Writer records some geometry writes itself, so in Writer all geometry writes of an edit run under `UndoLock` and only this step stays. A change of fill (`fill_color`, `fill_style` or `gradient`) also remembers the gradient, hatch or picture of the fill being replaced, which LibreOffice clears when `FillStyle` changes.
- **Chart edits**: `plugin/calc/charts.py` keeps a clone of the chart2 diagram and title and the page background. The data is saved only when the call passes `headers` and `rows`, because writing data cuts a chart off from its Writer table. The edit's group has one entry before the change (Undo) and one after it (Redo), because Calc records a new `data_range` itself and re-derives the series on Undo and Redo; our write has to run last in both directions.

An object removed by hand since the edit is skipped. One limit remains in Calc: LibreOffice's own Redo of a chart insert brings the chart back as `Object N`, so a later chart edit in the same Redo run is skipped.

## Styles (`line_style`, Gradient, Transparency)
- `line_style='none'` removes the outline (`LineStyle=NONE`) even when `line_color` or `line_width` is passed, and `LineWidth` does not pad `BoundRect` when `LineStyle=NONE`. Adjacent fill-only polygons sharing an edge can still show thin light seams under LibreOffice's anti-aliased rendering (two 50%-covered edges composite to 75% opacity over the page background); to close anti-aliasing seams between touching faces, match `line_color` to `fill_color` with a thin `line_width` (e.g. `15–20`, 0.15–0.20 mm).
- `fill_color`, `line_color`, and `text_color` clear theme complex colours through the shared `clear_complex_color` helper (`plugin/doc/visual_helpers.py`) so OOXML export writes the updated RGB instead of a stale theme link: `FillComplexColor` / `LineComplexColor` take a typed null `com.sun.star.util.XComplexColor`, while `CharComplexColor` sets `CharColorTheme = -1`. On non-empty shapes whose text lives on the shape itself, `shape_upsert` also applies `text_color`, `font_size`, `font_name`, `bold` and `italic` across existing runs so run-level `<a:rPr>` formatting (including scheme colours from `.pptx`) does not win; Writer shapes with an attached text box (`TextBox=True`) are skipped so Writer text-box runs and redlines stay unchanged. A Writer `TextFrame` has no `Char*` properties on the frame object (`GetFramePropertyMap`, `sw/source/core/unocore/unomap1.cxx:786-819`), so those writes go only to its top-level paragraphs and a successful format is not reported as a failed `CharWeight` (or other `Char*`) property; a format that fails on a paragraph, or that was requested on an empty frame, is reported as failed. Shapes cloned by `design_apply` and PPT-Master import clear `FillComplexColor`, `LineComplexColor`, and `CharComplexColor` when copying RGB colours.
- `gradient=[c1, c2, ...]` (≥2 colours) and `gradient_angle` (degrees) build a linear `awt.Gradient2` with evenly spaced `ColorStops`.
- `transparency` and `line_transparency` accept `0..100` percent (`FillTransparence` / `LineTransparence`).
- `flip_h` / `flip_v` mirror `CustomShape` presets in place via `MirroredX`/`MirroredY` in `CustomShapeGeometry` without changing the bounding box in either Writer or Draw (non-custom shapes report them in `failed_props`). Negative `width`/`height` spans are normalized to top-left + positive size on non-line shapes and never mirror.

## Colour Formats and `wa.color`
Every colour parameter accepts hex (`#RGB`, `#RRGGBB`, `0xRRGGBB`), CSS/X11 names, `rgb()`/`rgba()`, non-negative 24-bit ints, or 3-element RGB tuples/lists. In Python scripts, `wa.color` provides:
- `wa.color.lerp(a, b, t)` — linear interpolation (`t` clamped to `0..1`) returning `'#RRGGBB'`.
- `wa.color.ramp(colors, n)` — `n` evenly spaced colours along `colors`.
- `wa.color.shade(color, amount)` — darken (`-1..0`) toward black or lighten (`0..1`) toward white.
- `wa.color.hsl(h, s, l)` — HSL (`h` in degrees mod 360, `s`/`l` in `0..1`) to `'#RRGGBB'`.

## Worked Examples (Python Scripts)
```python
import math
import writeragent as wa

# 1. Page fit with page.get_info
info = wa.page.get_info(fit_width=16, fit_height=9, align="center")
box = info["fit"]  # {"x": ..., "y": ..., "width": ..., "height": ..., "scale": ...}

# 2. Triangle grid with wa.color.ramp
colors = wa.color.ramp(["#1D4ED8", "#93C5FD"], 6)
wa.shape.upsert_many(shapes=[
    {"action": "create", "shape_type": "triangle", "name": f"tri_{i}",
     "x": box["x"] + (i % 3) * 3000, "y": box["y"] + (i // 3) * 3000,
     "width": 2500, "height": 2500, "fill_color": colors[i], "line_style": "none"}
    for i in range(6)
])

# 3. Triangle fan using polygon points
cx, cy, r = box["x"] + box["width"] // 2, box["y"] + box["height"] // 2, 3000
fan = []
for k in range(6):
    a0, a1 = math.radians(k * 60), math.radians((k + 1) * 60)
    fan.append({
        "action": "create", "shape_type": "polygon", "name": f"fan_{k}",
        "points": [[cx, cy], [round(cx + r * math.cos(a0)), round(cy + r * math.sin(a0))],
                   [round(cx + r * math.cos(a1)), round(cy + r * math.sin(a1))]],
        "fill_color": wa.color.hsl(k * 60, 0.7, 0.55),
    })
wa.shape.upsert_many(shapes=fan)

# 4. Group by match
wa.shape.group(match="fan_*", name="color_wheel")

# 5. Rotate about a point and inspect rendered pixels with wa.image.get_array
wa.shape.upsert("create", shape_type="rectangle", name="arm", x=6000, y=5000,
                width=4000, height=2000, rotation_angle=45, rotation_origin="top_left",
                fill_color="#DC2626")
rgba = wa.image.get_array(page=0)
red_mask = (rgba[:, :, 0] > 200) & (rgba[:, :, 1] < 60) & (rgba[:, :, 2] < 60)
```

## Open

- Vertical align/distribute still compares coordinates from mixed anchor frames (inline vs page, and so on) (`FU-GROUPED-SHAPES-3`).
- `shape_align`, `shape_distribute`, and `_outside_page` use raw `Position` and `Size`; use the unrotated box or the `bbox` for rotated shapes `[3415]`.
- The partial-group warning should also name mark-protected objects and objects on another page (`FU-GROUPED-SHAPES-3`).
- `shape_delete_many` cannot roll back group-member removals; a pre-check could refuse mixed deletes `[3402]`.
- Support non-centre `rotation_origin` on flipped presets `[3416]` and verify the matrix-centre read for rotated children of Writer groups and on right-to-left Calc sheets `[3417]`.
- The chat snapshot line prints the unrotated position with no rotation marker `[3420]`.
- Verify `bbox` for Calc cell-anchored and RTL-sheet shapes and Writer `ZOrder` with text boxes `[3395]`. Map integer `z` to real slots in Writer documents with text boxes `[3406]`. Verify group-member coordinates after `shape_group`, seen in a probe `[3476]`.
- `FillTransparenceGradient` `[3396]`. An opt-in "seal edges" hairline for `line_style='none'` seams `[3466]`. The Draw canvas line gives page size but not borders `[3459]`. Check `shape_upsert`'s parameter docs for the return-value and origin wording `[3460]`.
- The sunset summary could tell "created then rolled back" from "created and grouped" `[3455]`.
