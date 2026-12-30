# Edit-check known failures (classified)

Classification of every entry in the `KNOWN_FAILURES` tables in `tests/edit_checks/`.

Categories:
- **Product bug**: WriterAgent behavior under `plugin/` to fix.
- **Documented limit**: intentional behavior or trade-off already documented in code/design.
- **LibreOffice / upstream**: LibreOffice core or UNO behavior (file and function cited where verified).
- **`.docx`-only**: `.docx` save/reload difference only; set aside because `.odt` is the native format.
- **`.xlsx`-only**: `.xlsx` save/reload difference only; set aside because `.ods` is the native format.
- **`.pptx`-only**: `.pptx` save/reload difference only; set aside because `.odp` is the native format.

Markers:
- **(not verified)**: the failing step happens inside LibreOffice after a single plain UNO call, but the exact LibreOffice function or mismatch has not been traced yet.
- **(cause not traced)**: the failing edit is a WriterAgent tool whose defect has not been traced yet.

## Summary

| Table | Total | Product bug | Documented limit | LibreOffice / upstream | `.docx`-only / `.xlsx`-only / `.pptx`-only |
| --- | ---: | ---: | ---: | ---: | ---: |
| `writer_actions.py` `KNOWN_FAILURES` | 65 | 1 | 1 | 23 | 40 (`.docx`) |
| `calc_actions.py` `CALC_KNOWN_FAILURES` | 4 | 0 | 1 | 2 | 1 (`.xlsx`) |
| `calc_random.py` `CALC_RANDOM_KNOWN_FAILURES` | 7 | 0 | 0 | 7 | 0 |
| `impress_actions.py` `IMPRESS_KNOWN_FAILURES` (LO `< 26.8` gated) | 4 | 0 | 0 | 4 | 0 |
| `impress_actions.py` `DRAW_KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 |
| `two_ways.py` `KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 |
| `object_actions.py` `KNOWN_FAILURES` (non-`save`) | 18 | 13 | 0 | 5 | 0 |
| `object_actions.py` `KNOWN_FAILURES` (`save`) | 23 | 4 | 0 | 0 | 19 (2 `.docx`, 10 `.xlsx`, 7 `.pptx`) |
| `object_actions.py` `_known_for_version` (Calc, LO `< 26.8`) | 3 | 0 | 0 | 0 | 3 (`.xlsx`) |
| **Total** | **124** | **18** | **2** | **41** | **63** |

## `writer_actions.py` — `KNOWN_FAILURES` (65 entries)

### Non-`.docx` entries (25)

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `set a formula cell` | `undo` | LibreOffice / upstream | `sw_setString` (`sw/source/core/unocore/unotbl.cxx:680-694`) clears `RES_BOXATR_FORMULA`/`RES_BOXATR_VALUE` under `LockModify()` without undo. |
| `apply a paragraph style to the whole document` | `undo` | LibreOffice / upstream | `SwUnoCursorHelper::SetCursorPropertyValue` (`sw/source/core/unocore/unoobj.cxx:494`) writes `NumberingLevel` via `SetAttrListLevel` without an undo action (see `_NOT_UNDOABLE_PARA_PROPERTIES` in `plugin/writer/style_apply.py`). |
| `apply Text body to the whole document` | `undo` | LibreOffice / upstream | Same `NumberingLevel` non-undoable write path (`sw/source/core/unocore/unoobj.cxx:494`). |
| `create a conditional paragraph style` | `undo` | Product bug | `StyleCreate.execute` (`plugin/writer/styles.py`) wraps `insertByName` + `ParaStyleConditions` in `UndoStepOrRollback` yet records three undo steps. |
| `clone a page style with its headers` | `undo` | LibreOffice / upstream | `SwXPageStyle::SetPropertyValues_Impl` calls `DelAllUndoObj()` (`sw/source/core/unocore/unostyle.cxx:3176`, i64460), clearing the undo stack. |
| `import styles and overwrite` | `undo` | LibreOffice / upstream | Import is not undoable: `SwReader::Read` turns undo off (`sw/source/filter/basflt/shellio.cxx:163`, `DoUndo(false)`); `StyleImport.execute` also holds `UndoLock` for this call and warns the user that undo does not revert the import; the `HyperLinkURL` loss and Heading 1 `CharColor` change on undo are not traced. |
| `import only missing styles` | `undo` | LibreOffice / upstream | Import is not undoable: `SwReader::Read` turns undo off (`sw/source/filter/basflt/shellio.cxx:163`); same `UndoLock` and warning from `StyleImport.execute`; the `HyperLinkURL` loss on undo is not traced. |
| `import page styles` | `undo` | LibreOffice / upstream | `SwReader::Read` calls `DelAllUndoObj()` (`sw/source/filter/basflt/shellio.cxx:155`) when `load_page` is True, emptying the undo stack. |
| `import frame styles` | `undo` | LibreOffice / upstream (not verified) | Import is not undoable: `SwReader::Read` turns undo off (`sw/source/filter/basflt/shellio.cxx:163`); same `UndoLock` and warning from `StyleImport.execute`; the recorded failure is only the `HyperLinkURL` loss on undo, which is not traced. |
| `import list styles` | `undo` | LibreOffice / upstream (not verified) | Import is not undoable: `SwReader::Read` turns undo off (`sw/source/filter/basflt/shellio.cxx:163`); same `UndoLock` and warning from `StyleImport.execute`; the recorded failure is only the `HyperLinkURL` loss on undo, which is not traced. |
| `set the page size` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (`sw/source/core/unocore/unostyle.cxx:3176`, i64460). |
| `set the page margins` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `switch a footer off` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `switch a footer on` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `stop sharing a header or footer` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the header or footer height` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the page background` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the page numbering` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the page columns` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `add a watermark` | `undo` | LibreOffice / upstream | `PageSetWatermark.execute` (`plugin/writer/watermark.py`) triggers `SwXPageStyle::SetPropertyValues_Impl` -> `DelAllUndoObj()` (`sw/source/core/unocore/unostyle.cxx:3176`, i64460). |
| `change the watermark` | `undo` | LibreOffice / upstream | Same `DelAllUndoObj()` behavior on page-style write (i64460). |
| `remove the watermark` | `undo` | LibreOffice / upstream | Same `DelAllUndoObj()` behavior on page-style write (i64460). |
| `clean up heading bookmarks` | `undo` | Documented limit | By design: `cleanup_mcp_bookmarks` (`plugin/writer/specialized/bookmarks.py`) runs inside `_untracked`, which locks undo. |
| `create a section over a selection` | `undo` | LibreOffice / upstream (not verified) | `SectionCreate.execute` (`plugin/writer/specialized/sections.py`) makes one plain `insertTextContent(cursor, section, True)` call inside `_commit`; the failing undo is LibreOffice's; LibreOffice function not yet identified. |
| `create a section by locator` | `undo` | LibreOffice / upstream (not verified) | LibreOffice loses the text a comment marks when the section around it is undone (board issue 82; depends on the drawn paragraph). |

### `.docx`-only entries (40, set aside — `.odt` is native)

All 40 `save.docx` entries in `writer_actions.KNOWN_FAILURES` describe `.docx`-only save/reload differences (none cite `.odt`):
- **Page / watermark / style (10):** `apply Text body to the whole document`, `remove the watermark`, `set the page size`, `set the page margins`, `set the page columns`, `add a watermark`, `change the watermark`, `insert a page break with a page style`, `stop sharing a header or footer`, `apply a character style`.
- **Footnotes / endnotes (4):** `add a footnote with its own label`, `add an endnote with its own label`, `give a footnote a label`, `give an endnote a label`.
- **Indexes / TOC / bookmarks (15):** `create a toc index`, `create an alphabetical index`, `create an illustration index`, `create a table index`, `create an object index`, `create a user index`, `create a bibliography index`, `create an index in place of text`, `add a bibliography index mark`, `change a contents row's link`, `update the indexes`, `insert a contents row before`, `rename a bookmark`, `bookmark the caret`, `bookmark a selection`.
- **Sections (9):** `create a section over a selection`, `create a section by locator`, `set section margins`, `hide a section`, `hide a section on a condition`, `rename a section`, `remove a section password`, `set a section password`, `protect a section`.
- **Comments (2):** `reply to a comment`, `resolve a comment with a closing reply`.

## `calc_actions.py` — `CALC_KNOWN_FAILURES` (4 entries)

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `write_over_2000_cells` | `undo` | Documented limit | Above 2,000 changed cells, `CellManipulator.commit` (`plugin/calc/manipulator.py`) intentionally chooses `setDataArray` for speed over the empty-cell undo quirk. |
| `pivot_create_page_fields` | `save.xlsx` | `.xlsx`-only | LibreOffice does not keep a page filter's chosen value in `.xlsx`. |
| `pivot_refresh` | `undo` | LibreOffice / upstream | `ScDBDocFunc::RefreshPivotTables` (`sc/source/ui/docshell/dbdocfun.cxx:1962`) is intentionally not undoable in Calc because it mutates the pivot cache. |
| `sheet_delete` | `undo` | LibreOffice / upstream | `ScDocument::DeleteTab` removes pivot tables (`sc/source/core/data/document.cxx:688`), and `ScUndoDeleteTab::Undo` (`sc/source/ui/undo/undotab.cxx:384-455`) never restores `ScDPCollection`. |

## `calc_random.py` — `CALC_RANDOM_KNOWN_FAILURES` (7 entries)

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `random_replace` | `undo` | LibreOffice / upstream | Undo of Replace All can leave formula results stale (board issue 57). |
| `random_insert` | `undo` | LibreOffice / upstream | Undo of an inserted row or column can drop number formats (board issue 88). |
| `random_delete` | `undo` | LibreOffice / upstream | Undo of a deleted row or column can drop number formats (board issue 88). |
| `random_copy_block` | `undo` | LibreOffice / upstream | Undo of a copied block leaves dependent sums stale (follow-up 7784). |
| `random_write_formula` | `undo` | LibreOffice / upstream | Undo leaves an inherited percent format on General formula cells (follow-up 7785). |
| `random_fill` | `undo` | LibreOffice / upstream | Undo leaves an inherited percent format on General formula cells (follow-up 7785). |
| `random_style` | `undo` | LibreOffice / upstream | Undo leaves an inherited percent format on General formula cells (follow-up 7785). |

## `impress_actions.py` (0 static, 4 version-gated for LO `< 26.8`)

`IMPRESS_KNOWN_FAILURES` and `DRAW_KNOWN_FAILURES` are both empty. `impress_known_failures_for_version` adds 4 entries on LibreOffice `< 26.8`:

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `slide_delete` | `undo` | LibreOffice / upstream | `SdrObject::MakeNameUnique` (`svx/source/svdraw/svdobj.cxx`) renames shapes after the first on slide-delete undo on LO `< 26.8` (fixed in LO commit `9cab0b1bc03e`). |
| `slide_move_earlier` | `landed` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug during `SdrModel::MovePage` (`svx/source/svdraw/svdmodel.cxx`) on LO `< 26.8`. |
| `slide_move_earlier` | `neighbours` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug during `SdrModel::MovePage` on LO `< 26.8`. |
| `slide_move_earlier` | `undo` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug leaves shapes renamed after undo on LO `< 26.8`. |

## `object_actions.py` — `KNOWN_FAILURES` (41 entries)

Note: `shape_group` no longer has a duplicate-undo entry; `GroupShapes.execute` (`plugin/draw/shapes.py`) wraps grouping in `UndoStepOrRollback` and currently fails `landed` in Writer instead.

### Non-`save` entries (18)

| Apps | Action(s) | Check | Category | One-line reason |
| --- | --- | --- | --- | --- |
| writer, calc, impress, draw (4) | `shape_create_connector` | `landed` | Product bug | `_execute_upsert_shape` (`plugin/draw/shapes.py`) sets `Position`/`Size` on a `ConnectorShape` without `StartPosition`/`EndPosition`, leaving width/height zero (`svx/source/svdraw/svdoedge.cxx` `SdrEdgeObj::NbcSetSnapRect`). |
| writer (1) | `shape_group` | `landed` | Product bug (cause not traced) | Writer `shape_group` does not leave the expected group/member state after grouping. |
| writer (2) | `image_anchor`, `image_alignment` | `neighbours` | Product bug | Re-anchoring via `AnchorType` in `ImageSetProperties.execute` (`plugin/writer/images/images.py`) triggers a LibreOffice stacking reorder to the top; LibreOffice function not yet identified; fix is restoring `ZOrder` in `ImageSetProperties.execute`. |
| writer, calc, impress, draw (4) | `shape_many_fail` | `refused` | Product bug | `UpsertShapesMany.execute` (`plugin/draw/shapes.py`) forwards `res["code"]`, which is generic `TOOL_EXECUTION_ERROR` instead of a specific missing-shape code. |
| writer (2) | `shape_edit_end_points`, `shape_edit_flip` | `undo` | Product bug | `_execute_upsert_shape` writes geometry under `UndoLock` and records its own undo step via `_record_shape_edit_undo` (`plugin/draw/shapes.py`), yet undo does not restore the prior state. |
| writer (1) | `chart_delete` | `undo` | LibreOffice / upstream (not verified) | `WriterEmbeds.remove` (`plugin/calc/charts.py`) calls `dispose()` once; LibreOffice records the delete (`SwXFrame::dispose`, `sw/source/core/unocore/unoframe.cxx:2608-2634` -> `DocumentLayoutManager::DelLayoutFormat`, `sw/source/core/doc/DocumentLayoutManager.cxx:193-242`, or `DeleteAttributes` for as-character frames); what undo fails to restore is not traced. |
| writer (1) | `image_delete` | `undo` | LibreOffice / upstream (not verified) | `delete_graphic` (`plugin/doc/visual_helpers.py`) calls `dispose()` once; LibreOffice records the delete via the same `SwXFrame::dispose` path; what undo fails to restore is not traced. |
| writer (2) | `image_anchor`, `image_alignment` | `undo` | LibreOffice / upstream (not verified) | `ImageSetProperties.execute` (`plugin/writer/images/images.py`) writes `AnchorType`/`HoriOrient` with one `setPropertyValue` each and `picture_undo_names` (`plugin/writer/images/image_tools.py`) records only `GraphicCrop` for a Writer picture frame; the failing undo is LibreOffice's; LibreOffice function not yet identified. |
| calc (1) | `chart_delete` | `undo` | LibreOffice / upstream | `ScChartsObj::removeByName` (`sc/source/ui/unoobj/chartuno.cxx:269-285`) drops the chart listener and only records `SdrUndoDelObj`. |

### `save` entries (23)

The check is the format in the category column, such as `save.docx`; `shape_create_connector` is listed under each app's own format (`save.odt`, `save.ods`, `save.odp`, `save.odg`).

| Apps | Action(s) | Category | One-line reason |
| --- | --- | --- | --- |
| writer, calc, impress, draw (4) | `shape_create_connector` | Product bug | Same cause as `shape_create_connector` `landed`: `_execute_upsert_shape` (`plugin/draw/shapes.py`) creates a `ConnectorShape` without `StartPosition`/`EndPosition`, leaving zero geometry so ODF import drops it (`SdXMLConnectorShapeContext::startFastElement`, `xmloff/source/draw/ximpshap.cxx:1913-1934`). |
| writer (1) | `frame_insert_in_frame` | `.docx`-only | LibreOffice drops the text of a frame inside a frame from `.docx`. |
| writer (1) | `form_create_one` | `.docx`-only | `.docx` stores the new control as a content control in the text, not as a control shape. |
| calc (3) | `shape_diagram_horizontal_flow`, `shape_diagram_vertical_flow`, `shape_diagram_grid` | `.xlsx`-only | The connector loops around two shapes that stand close together, and `.xlsx` has another loop. |
| calc (5) | `form_create_one`, `form_create_many`, `form_edit_rename`, `form_edit_place_size`, `form_delete` | `.xlsx`-only | LibreOffice drops most form controls from `.xlsx` (board issue 128). |
| calc (1) | `chart_create` | `.xlsx`-only | LibreOffice drops the chart's name from `.xlsx` (board issue 21). |
| calc (1) | `shape_edit_rotate_about_point` | `.xlsx`-only | Turning about a point leaves the shape above row 1, where `.xlsx` has no cell to anchor it. |
| impress (2) | `shape_diagram_horizontal_flow`, `shape_diagram_grid` | `.pptx`-only | The connector loops around two shapes that stand close together, and `.pptx` has another loop. |
| impress (1) | `chart_titles` | `.pptx`-only | `.pptx` has one chart title, so the subtitle joins it. |
| impress (1) | `image_alt_text` | `.pptx`-only | LibreOffice drops a picture's title from `.pptx` (board issue 129). |
| impress (2) | `math_insert_latex`, `math_insert_mathml` | `.pptx`-only | LibreOffice opens a formula from `.pptx` as a picture (board issue 130). |
| impress (1) | `shape_edit_flip` | `.pptx`-only | LibreOffice reattaches the connector of a flipped shape on the wrong side from `.pptx` (board issue 131). |

### Calc version-gated `save.xlsx` entries (3, LO `< 26.8`)

`_known_for_version` adds 3 entries for Calc on LibreOffice `< 26.8` (`shape_diagram_vertical_flow` is also affected, but already has a version-independent entry above):

| Apps | Action(s) | Check | Category | One-line reason |
| --- | --- | --- | --- | --- |
| calc (3) | `shape_connect`, `shape_diagram_custom`, `shape_edit_rotate` | `save.xlsx` | `.xlsx`-only | LibreOffice before 26.8 swaps the width and height of a shape turned by 90 degrees in `.xlsx`. |

## `two_ways.py` — `KNOWN_FAILURES` (0 entries)

Empty.
