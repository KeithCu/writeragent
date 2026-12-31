# Edit-check known failures (classified)

Classification of every entry in the `KNOWN_FAILURES` tables in `tests/edit_checks/`.

Categories:
- **Product bug**: WriterAgent behavior under `plugin/` to fix.
- **Documented limit**: intentional behavior or trade-off already documented in code/design.
- **LibreOffice / upstream**: LibreOffice core or UNO behavior (file and function cited where verified). "Board issue" numbers are in the private board repo.
- **Format limit**: the file format has no place for what the edit wrote.
- **Harmless**: the document or file holds the right result, and something the reader does not see reads back differently after reopening or undo.

A `save` entry names the format that fails, as in `save.docx`, and an entry for one format does not hide a failure in another. The native formats (`.odt`, `.ods`, `.odp`, `.odg`) and the Office formats (`.docx`, `.xlsx`, `.pptx`) count the same: a WriterAgent bug in either one gets fixed.

Markers:
- **(not verified)**: the failing step happens inside LibreOffice after a single plain UNO call, but the exact LibreOffice function or mismatch has not been traced yet.
- **(cause not traced)**: what makes the edit fail has not been traced yet.

## Summary

| Table | Total | Product bug | Documented limit | LibreOffice / upstream | Format limit | Harmless |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `writer_actions.py` `KNOWN_FAILURES` (non-`save`) | 25 | 1 | 1 | 23 | 0 | 0 |
| `writer_actions.py` `KNOWN_FAILURES` (`save`) | 40 | 0 | 0 | 18 | 12 | 10 |
| `calc_actions.py` `CALC_KNOWN_FAILURES` | 4 | 0 | 1 | 3 | 0 | 0 |
| `calc_random.py` `CALC_RANDOM_KNOWN_FAILURES` | 7 | 0 | 0 | 7 | 0 | 0 |
| `impress_actions.py` `IMPRESS_KNOWN_FAILURES` (LO `< 26.8` gated) | 4 | 0 | 0 | 4 | 0 | 0 |
| `impress_actions.py` `DRAW_KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 | 0 |
| `two_ways.py` `KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 | 0 |
| `object_actions.py` `KNOWN_FAILURES` (non-`save`) | 18 | 11 | 0 | 5 | 0 | 2 |
| `object_actions.py` `KNOWN_FAILURES` (`save`) | 23 | 9 | 0 | 11 | 3 | 0 |
| `object_actions.py` `_known_for_version` (Calc, LO `< 26.8`) | 3 | 0 | 0 | 3 | 0 | 0 |
| **Total** | **124** | **21** | **2** | **74** | **15** | **12** |

`save` entries by format:

| Table | Native | Office |
| --- | ---: | ---: |
| `writer_actions.py` | 0 | 40 (`.docx`) |
| `calc_actions.py` | 0 | 1 (`.xlsx`) |
| `object_actions.py` | 4 (one each) | 19 (2 `.docx`, 10 `.xlsx`, 7 `.pptx`), and 3 more `.xlsx` before LibreOffice 26.8 |

## `writer_actions.py` — `KNOWN_FAILURES` (65 entries)

### Non-`save` entries (25)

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
| `create a section over a selection`, `create a section by locator` | `undo` | LibreOffice / upstream | Undo of an inserted section deletes the bookmarks and comment ranges inside it (board issue 82). Depends on the drawn paragraph. |

### `save` entries (40, all `.docx`)

| Actions | Category | One-line reason |
| --- | --- | --- |
| `add a footnote with its own label`, `add an endnote with its own label`, `give a footnote a label`, `give an endnote a label` | LibreOffice / upstream | A note's own label is repeated in the text on every save (board issue 126). |
| `protect a section`, `set a section password` | LibreOffice / upstream | A protected section adds an empty paragraph to every note (board issue 127). |
| `create an alphabetical index`, `create an illustration index`, `create a table index`, `create an object index`, `create a user index`, `create a bibliography index`, `create an index in place of text` | LibreOffice / upstream | An index without entries becomes plain text (board issue 132). |
| `add a bibliography index mark` | LibreOffice / upstream | The mark becomes plain text (board issue 25). |
| `reply to a comment`, `resolve a comment with a closing reply` | LibreOffice / upstream | A reply loses which comment it answers (board issue 27). |
| `insert a page break with a page style` | LibreOffice / upstream (cause not traced) | One section fewer is read back after the new page break. Depends on the drawn paragraph and style. |
| `set section margins` | LibreOffice / upstream | A section's margins are written to `.docx` (`MSWordExportBase::SectionProperties`, `sw/source/filter/ww8/wrtw8sty.cxx`) but are not read back (`SectionPropertyMap::ApplySectionProperties`, `sw/source/writerfilter/dmapper/PropertyMap.cxx`). |
| `create a section over a selection`, `create a section by locator`, `rename a section`, `hide a section`, `hide a section on a condition`, `remove a section password` | Format limit | A `.docx` section has no name, hidden state, condition or password. |
| `rename a bookmark`, `bookmark the caret`, `bookmark a selection` | Format limit | Bookmark names have no spaces and at most 40 characters. Depends on the drawn name. |
| `stop sharing a header or footer` | Format limit | One "different odd and even pages" setting covers headers and footers together. |
| `apply a character style` | Format limit | A run holds one character style, and a linked word already has the link's. Depends on the drawn word. |
| `set the page columns` | Format limit | `.docx` has one set of columns per section: the page's columns come back on text sections (`SectionPropertyMap::CloseSectionGroup`, `sw/source/writerfilter/dmapper/PropertyMap.cxx`), and a section already there keeps only its own (`MSWordExportBase::SectionProperties`, `sw/source/filter/ww8/wrtw8sty.cxx`). |
| `set the page size` | Harmless | The tab stops of unused header, footer and index styles move, and unused page styles get the new size. A page side over about 1155 mm is cut to that on export (`DocxAttributeOutput::FormatFrameSize`, `sw/source/filter/ww8/docxattributeoutput.cxx`); the check does not report this. |
| `set the page margins` | Harmless | The tab stops of unused header, footer and index styles move. |
| `add a watermark`, `change the watermark` | Harmless | The watermark is saved right; its text and the unused Endnote page style read back differently. |
| `remove the watermark` | Harmless | The logo and the caption frame swap their stacking order when a `.docx` with a watermark is reopened. |
| `apply Text body to the whole document`, `change a contents row's link` | Harmless | The `_toc` bookmark of a heading that is no longer a heading or a link target is left out. After the first edit, a link to that heading already leads nowhere in the open document. |
| `create a toc index`, `update the indexes`, `insert a contents row before` | Harmless | Contents rows get another link character style. The last one depends on the drawn row. |

## `calc_actions.py` — `CALC_KNOWN_FAILURES` (4 entries)

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `write_over_2000_cells` | `undo` | Documented limit | Above 2,000 changed cells, `CellManipulator.commit` (`plugin/calc/manipulator.py`) intentionally chooses `setDataArray` for speed over the empty-cell undo quirk. |
| `pivot_create_page_fields` | `save.xlsx` | LibreOffice / upstream (not verified) | The chosen value of a page filter is not kept in `.xlsx`. |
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
| writer (2) | `shape_edit_end_points`, `shape_edit_flip` | `undo` | Harmless | Undo brings back the same angle written as a negative number, and a size that is off by 2/100 mm. |
| writer (1) | `chart_delete` | `undo` | LibreOffice / upstream (not verified) | `WriterEmbeds.remove` (`plugin/calc/charts.py`) calls `dispose()` once; LibreOffice records the delete (`SwXFrame::dispose`, `sw/source/core/unocore/unoframe.cxx:2608-2634` -> `DocumentLayoutManager::DelLayoutFormat`, `sw/source/core/doc/DocumentLayoutManager.cxx:193-242`, or `DeleteAttributes` for as-character frames); what undo fails to restore is not traced. |
| writer (1) | `image_delete` | `undo` | LibreOffice / upstream (not verified) | `delete_graphic` (`plugin/doc/visual_helpers.py`) calls `dispose()` once; LibreOffice records the delete via the same `SwXFrame::dispose` path; what undo fails to restore is not traced. |
| writer (2) | `image_anchor`, `image_alignment` | `undo` | LibreOffice / upstream (not verified) | `ImageSetProperties.execute` (`plugin/writer/images/images.py`) writes `AnchorType`/`HoriOrient` with one `setPropertyValue` each and `picture_undo_names` (`plugin/writer/images/image_tools.py`) records only `GraphicCrop` for a Writer picture frame; the failing undo is LibreOffice's; LibreOffice function not yet identified. |
| calc (1) | `chart_delete` | `undo` | LibreOffice / upstream | `ScChartsObj::removeByName` (`sc/source/ui/unoobj/chartuno.cxx:269-285`) drops the chart listener and only records `SdrUndoDelObj`. |

### `save` entries (23)

| App | Action(s) | Check | Category | One-line reason |
| --- | --- | --- | --- | --- |
| writer, calc, impress, draw (4) | `shape_create_connector` | `save.odt`, `save.ods`, `save.odp`, `save.odg` | Product bug | Same cause as its `landed` entry: LibreOffice drops a connector of zero size when it opens the file (`SdXMLConnectorShapeContext::startFastElement`, `xmloff/source/draw/ximpshap.cxx`). |
| calc (3), impress (2) | `shape_diagram_horizontal_flow`, `shape_diagram_grid`, and in Calc `shape_diagram_vertical_flow` | `save.xlsx`, `save.pptx` | Product bug | Outside Writer the connector loops around two shapes that stand closer than twice its node distance, and the reopened Office file has another loop. |
| writer (1) | `frame_insert_in_frame` | `save.docx` | LibreOffice / upstream | A frame anchored to another frame (`AT_FRAME`) is dropped on export, because only frames anchored in a paragraph are collected (`sw::util::GetFramesInNode`, `sw/source/filter/ww8/writerhelper.cxx`, called from `SwWW8AttrIter::SwWW8AttrIter`). |
| writer (1) | `form_create_one` | `save.docx` | Format limit | The new control is stored as a content control in the text, not as a control shape. |
| calc (5) | `form_create_one`, `form_create_many`, `form_edit_rename`, `form_edit_place_size`, `form_delete` | `save.xlsx` | LibreOffice / upstream | Most form controls are dropped (board issue 128). |
| calc (1) | `chart_create` | `save.xlsx` | LibreOffice / upstream | The chart's name is dropped (board issue 21). |
| calc (1) | `shape_edit_rotate_about_point` | `save.xlsx` | Format limit | Turning about a point leaves the shape above row 1, where there is no cell to anchor it. |
| impress (1) | `chart_titles` | `save.pptx` | Format limit | A chart has one title, so the subtitle joins it. |
| impress (1) | `image_alt_text` | `save.pptx` | LibreOffice / upstream | A picture's title is dropped (board issue 129). |
| impress (2) | `math_insert_latex`, `math_insert_mathml` | `save.pptx` | LibreOffice / upstream | A formula comes back as a picture (board issue 130). |
| impress (1) | `shape_edit_flip` | `save.pptx` | LibreOffice / upstream | The connector of a flipped shape comes back attached on the wrong side (board issue 131). |

### Calc version-gated `save.xlsx` entries (3, LO `< 26.8`)

`_known_for_version` adds 3 entries in Calc on LibreOffice `< 26.8`. `shape_diagram_vertical_flow` is affected too, but already has an entry for every version above.

| App | Action(s) | Check | Category | One-line reason |
| --- | --- | --- | --- | --- |
| calc (3) | `shape_connect`, `shape_diagram_custom`, `shape_edit_rotate` | `save.xlsx` | LibreOffice / upstream (not verified) | The width and height of a shape turned by 90 degrees are swapped. |

[`saved_shapes.py`](saved_shapes.py) lists what LibreOffice changes about an untouched shape when it saves and reopens a file. The save check leaves those changes out, so they need no entries here.

## `two_ways.py` — `KNOWN_FAILURES` (0 entries)

Empty.
