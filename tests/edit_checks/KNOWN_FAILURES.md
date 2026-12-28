# Edit-check known failures (classified)

Classification of every entry in the `KNOWN_FAILURES` tables in `tests/edit_checks/`, as of master commit `1ffeef01e`.

Categories:
- **Product bug**: WriterAgent behavior under `plugin/` to fix.
- **Documented limit**: intentional behavior or trade-off already documented in code/design.
- **LibreOffice / upstream**: LibreOffice core or UNO behavior (file and function cited where verified).
- **`.docx`-only**: `.docx` save/reload difference only; set aside because `.odt` is the native format.
- **`.xlsx`-only**: `.xlsx` save/reload difference only; set aside because `.ods` is the native format.
- **Needs format split (deferred)**: `object_actions.py` groups native ODF and OOXML `save` diffs together without recording which format failed.

Markers:
- **(not verified)**: the failing step happens inside LibreOffice after a single plain UNO call, but the exact LibreOffice function or mismatch has not been traced yet.
- **(cause not traced)**: the failing edit is a WriterAgent tool whose defect has not been traced yet.

## Summary

| Table | Total | Product bug | Documented limit | LibreOffice / upstream | `.docx`-only / `.xlsx`-only | Needs format split (deferred) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `writer_actions.py` `KNOWN_FAILURES` | 69 | 1 | 2 | 24 | 42 (`.docx`) | 0 |
| `calc_actions.py` `CALC_KNOWN_FAILURES` | 4 | 0 | 1 | 2 | 1 (`.xlsx`) | 0 |
| `impress_actions.py` `IMPRESS_KNOWN_FAILURES` (LO `< 26.8` gated) | 4 | 0 | 0 | 4 | 0 | 0 |
| `impress_actions.py` `DRAW_KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 | 0 |
| `two_ways.py` `KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 | 0 |
| `object_actions.py` `KNOWN_FAILURES` (non-`save`) | 28 | 23 | 0 | 5 | 0 | 0 |
| `object_actions.py` `KNOWN_FAILURES` (`save`) | 78 | 1 | 0 | 4 | 0 | 73 |
| **Total** | **183** | **25** | **3** | **39** | **43** | **73** |

## `writer_actions.py` — `KNOWN_FAILURES` (69 entries)

### Non-`.docx` entries (27)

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
| `delete a comment thread by name` | `undo` | LibreOffice / upstream (not verified) | `CommentDelete.execute` (`plugin/writer/specialized/comments.py`) makes one plain `field.getAnchor().getText().removeTextContent(field)` call per comment inside `commit_or_rollback_mutation`, which reaches `SwTextField::DeleteTextField` (`sw/source/core/txtnode/atrfld.cxx:766-777`); the failing undo is LibreOffice's, and why it changes the text the reply's parent marks is not traced. |
| `delete comments by author` | `undo` | LibreOffice / upstream (not verified) | Same `removeTextContent` call inside `CommentDelete.execute` (`plugin/writer/specialized/comments.py`), reaching `SwTextField::DeleteTextField` (`sw/source/core/txtnode/atrfld.cxx:766-777`); the failing undo is LibreOffice's, and why it changes the text the reply's parent marks is not traced. |
| `create a section over a selection` | `undo` | LibreOffice / upstream (not verified) | `SectionCreate.execute` (`plugin/writer/specialized/sections.py`) makes one plain `insertTextContent(cursor, section, True)` call inside `_commit`; the failing undo is LibreOffice's; LibreOffice function not yet identified. |
| `rewrite one paragraph` | `landed` | Documented limit | HTML carries RGB values only, so rewriting a paragraph from exported HTML converts a theme color into a fixed RGB color (see `docs/writer/html-style-model-plan.md`, "theme colours (post-1.0)"). |

### `.docx`-only entries (42, set aside — `.odt` is native)

All 42 `save` entries in `writer_actions.KNOWN_FAILURES` describe `.docx`-only save/reload differences (none cite `.odt`):
- **Page / watermark / style (10):** `apply Text body to the whole document`, `remove the watermark`, `set the page size`, `set the page margins`, `set the page columns`, `add a watermark`, `change the watermark`, `insert a page break with a page style`, `stop sharing a header or footer`, `apply a character style`.
- **Footnotes / endnotes (4):** `add a footnote with its own label`, `add an endnote with its own label`, `give a footnote a label`, `give an endnote a label`.
- **Indexes / TOC / bookmarks (15):** `create a toc index`, `create an alphabetical index`, `create an illustration index`, `create a table index`, `create an object index`, `create a user index`, `create a bibliography index`, `create an index in place of text`, `add a bibliography index mark`, `change a contents row's link`, `update the indexes`, `insert a contents row before`, `rename a bookmark`, `bookmark the caret`, `bookmark a selection`.
- **Sections (9):** `create a section over a selection`, `create a section by locator`, `set section margins`, `hide a section`, `hide a section on a condition`, `rename a section`, `remove a section password`, `set a section password`, `protect a section`.
- **Comments (4):** `reply to a comment`, `resolve a comment with a closing reply`, `delete a comment thread by name`, `delete comments by author`.

## `calc_actions.py` — `CALC_KNOWN_FAILURES` (4 entries)

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `write_over_2000_cells` | `undo` | Documented limit | Above 2,000 changed cells, `CellManipulator.commit` (`plugin/calc/manipulator.py`) intentionally chooses `setDataArray` for speed over the empty-cell undo quirk. |
| `pivot_create_page_fields` | `save` | `.xlsx`-only | `page_filters` are dropped on `.xlsx` export/reload; set aside from native `.ods` behavior. |
| `pivot_refresh` | `undo` | LibreOffice / upstream | `ScDBDocFunc::RefreshPivotTables` (`sc/source/ui/docshell/dbdocfun.cxx:1962`) is intentionally not undoable in Calc because it mutates the pivot cache. |
| `sheet_delete` | `undo` | LibreOffice / upstream | `ScDocument::DeleteTab` removes pivot tables (`sc/source/core/data/document.cxx:688`), and `ScUndoDeleteTab::Undo` (`sc/source/ui/undo/undotab.cxx:384-455`) never restores `ScDPCollection`. |

## `impress_actions.py` (0 static, 4 version-gated for LO `< 26.8`)

`IMPRESS_KNOWN_FAILURES` and `DRAW_KNOWN_FAILURES` are both empty. `impress_known_failures_for_version` adds 4 entries on LibreOffice `< 26.8`:

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `slide_delete` | `undo` | LibreOffice / upstream | `SdrObject::MakeNameUnique` (`svx/source/svdraw/svdobj.cxx`) renames shapes after the first on slide-delete undo on LO `< 26.8` (fixed in LO commit `9cab0b1bc03e`). |
| `slide_move_earlier` | `landed` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug during `SdrModel::MovePage` (`svx/source/svdraw/svdmodel.cxx`) on LO `< 26.8`. |
| `slide_move_earlier` | `neighbours` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug during `SdrModel::MovePage` on LO `< 26.8`. |
| `slide_move_earlier` | `undo` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug leaves shapes renamed after undo on LO `< 26.8`. |

## `object_actions.py` — `KNOWN_FAILURES` (106 entries)

Note: `shape_group` no longer has a duplicate-undo entry; `GroupShapes.execute` (`plugin/draw/shapes.py`) wraps grouping in `UndoStepOrRollback` and currently fails `landed` in Writer instead.

### Non-`save` entries (28)

| Apps | Action(s) | Check | Category | One-line reason |
| --- | --- | --- | --- | --- |
| writer, calc, impress, draw (4) | `shape_create_connector` | `landed` | Product bug | `_execute_upsert_shape` (`plugin/draw/shapes.py`) sets `Position`/`Size` on a `ConnectorShape` without `StartPosition`/`EndPosition`, leaving width/height zero (`svx/source/svdraw/svdoedge.cxx` `SdrEdgeObj::NbcSetSnapRect`). |
| writer (1) | `shape_group` | `landed` | Product bug (cause not traced) | Writer `shape_group` does not leave the expected group/member state after grouping. |
| writer (2) | `image_anchor`, `image_alignment` | `neighbours` | Product bug | Re-anchoring via `AnchorType` in `ImageSetProperties.execute` (`plugin/writer/images/images.py`) triggers a LibreOffice stacking reorder to the top; LibreOffice function not yet identified; fix is restoring `ZOrder` in `ImageSetProperties.execute`. |
| writer, calc, impress, draw (4) | `shape_many_fail` | `refused` | Product bug | `UpsertShapesMany.execute` (`plugin/draw/shapes.py`) forwards `res["code"]`, which is generic `TOOL_EXECUTION_ERROR` instead of a specific missing-shape code. |
| writer (2) | `shape_edit_end_points`, `shape_edit_flip` | `undo` | Product bug | `_execute_upsert_shape` writes geometry under `UndoLock` and records its own undo step via `_record_shape_edit_undo` (`plugin/draw/shapes.py`), yet undo does not restore the prior state. |
| writer (1) | `chart_delete` | `undo` | LibreOffice / upstream (not verified) | `WriterEmbeds.remove` (`plugin/calc/charts.py`) calls `dispose()` once; LibreOffice records the delete (`SwXFrame::dispose`, `sw/source/core/unocore/unoframe.cxx:2608-2634` -> `DocumentLayoutManager::DelLayoutFormat`, `sw/source/core/doc/DocumentLayoutManager.cxx:193-242`, or `DeleteAttributes` for as-character frames); what undo fails to restore is not traced. |
| writer (1) | `image_delete` | `undo` | LibreOffice / upstream (not verified) | `delete_graphic` (`plugin/doc/visual_helpers.py`) calls `dispose()` once; LibreOffice records the delete via the same `SwXFrame::dispose` path; what undo fails to restore is not traced. |
| writer (2) | `image_anchor`, `image_alignment` | `undo` | LibreOffice / upstream (not verified) | `ImageSetProperties.execute` (`plugin/writer/images/images.py`) writes `AnchorType`/`HoriOrient` with one `setPropertyValue` each and `picture_undo_names` (`plugin/writer/images/image_tools.py`) records only `GraphicCrop` in Writer; the failing undo is LibreOffice's; LibreOffice function not yet identified. |
| calc (1) | `form_create_many` | `neighbours` | Product bug (cause not traced) | Calc `form_create` modifies more than its target. |
| calc (1) | `chart_delete` | `undo` | LibreOffice / upstream | `ScChartsObj::removeByName` (`sc/source/ui/unoobj/chartuno.cxx:269-285`) drops the chart listener and only records `SdrUndoDelObj`. |
| calc (1) | `form_create_many` | `undo` | Product bug | Calc `FormCreate.execute` / `_commit_form_batch` (`plugin/writer/specialized/forms.py`) leaves the new controls in place on undo despite `record_inserts=True`. |
| impress, draw (4) | `shape_fill_textboxes`, `shape_fill_control` | `undo` | Product bug | `FillDrawFields.execute` (`plugin/draw/field_fill.py`) wraps edits in `WriterCompoundUndo` yet records no undo step. |
| impress, draw (4) | `math_insert_latex`, `math_insert_mathml` | `undo` | Product bug | `InsertMathDraw.execute` (`plugin/draw/math_insert.py`) calls `add_shape_insert_undo`, yet undo leaves the new OLE math shape in place. |

### `save` entries (78)

#### Draw (5, `.odg` only)

`draw_save_snapshots` (`tests/edit_checks/impress.py`) saves `.odg` only. All 5 rows were run individually via `tests/edit_checks/run.py --app draw-objects --actions <action>`:

| Action | Observed `[.odg]` diff | Category | One-line reason |
| --- | --- | --- | --- |
| `shape_edit_fill` | `slides[1].shapes[7].fill.theme: open -->-1 saved -->4` | LibreOffice / upstream | `XMLComplexColorExport::doExport` (`xmloff/source/text/XMLComplexColorExport.cxx:39`) writes no complex-color element for `ThemeColorType::Unknown`, so `.odg` reload re-inherits the parent style's theme. The allowance for this in `_save_rule` (`tests/edit_checks/impress.py`) does not apply: the edited shape is the text box `ObjText`, whose fill and outline are `NONE` before the edit (`TextProperties::ForceDefaultAttributes`, `svx/source/sdr/properties/textproperties.cxx`), so the saved-before snapshot has no `theme` for the rule to compare. |
| `shape_edit_outline` | `slides[1].shapes[7].outline.theme: open -->-1 saved -->4` | LibreOffice / upstream | Same `XMLComplexColorExport::doExport` omission for `ThemeColorType::Unknown`; same reason the `_save_rule` allowance does not apply (see `shape_edit_fill`). |
| `shape_many_mixed` | `slides[1].shapes[7].fill.theme: open -->-1 saved -->4` | LibreOffice / upstream | Same `XMLComplexColorExport::doExport` omission for `ThemeColorType::Unknown`; same reason the `_save_rule` allowance does not apply (see `shape_edit_fill`). |
| `shape_many_fail` | `slides[1].shapes[7].fill.theme: open -->-1 saved -->4` | LibreOffice / upstream | Same `XMLComplexColorExport::doExport` omission for `ThemeColorType::Unknown`; same reason the `_save_rule` allowance does not apply (see `shape_edit_fill`). |
| `shape_create_connector` | `slides[1].shapes: count delta open=+1 saved=0` | Product bug | Same cause as `shape_create_connector` `landed`: `_execute_upsert_shape` (`plugin/draw/shapes.py`) creates a `ConnectorShape` without `StartPosition`/`EndPosition`, leaving zero geometry so ODF import drops it (`SdXMLConnectorShapeContext::startFastElement`, `xmloff/source/draw/ximpshap.cxx:1913-1934`). |

#### Writer, Calc, and Impress (73, deferred)

These 73 entries are deferred because `object_actions.py` records one reason across both native ODF and OOXML formats; earlier runs show Writer includes `.odt` failures, so none of these can be presumed OOXML-only without splitting per format.

| App | Count | Format scope | Category | Actions |
| --- | ---: | --- | --- | --- |
| writer | 23 | `.odt` and `.docx` (`writer_save_snapshots`, `tests/edit_checks/writer.py`) | Needs format split (deferred) | `shape_create_preset`, `shape_create_textbox`, `shape_create_line`, `shape_create_connector`, `shape_create_polygon`, `shape_edit_text`, `shape_edit_arrowheads`, `shape_edit_flip`, `shape_many_create`, `shape_many_mixed`, `shape_connect`, `shape_diagram_horizontal_flow`, `shape_diagram_vertical_flow`, `shape_diagram_grid`, `shape_diagram_custom`, `shape_group`, `shape_ungroup`, `shape_delete_on_page`, `shape_delete_list`, `shape_delete_pattern`, `frame_insert_page`, `frame_insert_in_frame`, `form_create_one` |
| calc | 23 | `.ods` and `.xlsx` (`calc_save_snapshots`, `tests/edit_checks/calc.py`) | Needs format split (deferred) | `shape_create_preset`, `shape_create_textbox`, `shape_create_connector`, `shape_create_polygon`, `shape_edit_flip`, `shape_stack_back`, `shape_rename`, `shape_many_create`, `shape_many_mixed`, `shape_connect`, `shape_diagram_horizontal_flow`, `shape_diagram_vertical_flow`, `shape_diagram_grid`, `shape_diagram_custom`, `shape_group`, `shape_ungroup`, `chart_create`, `image_insert_page`, `form_create_one`, `form_create_many`, `form_edit_rename`, `form_edit_place_size`, `form_delete` |
| impress | 27 | `.odp` and `.pptx` (`impress_save_snapshots`, `tests/edit_checks/impress.py`) | Needs format split (deferred) | `shape_create_preset`, `shape_create_textbox`, `shape_create_line`, `shape_create_connector`, `shape_create_polygon`, `shape_edit_end_points`, `shape_edit_text`, `shape_edit_fill`, `shape_edit_outline`, `shape_edit_font`, `shape_edit_flip`, `shape_stack_back`, `shape_stack_front`, `shape_many_create`, `shape_many_mixed`, `shape_many_fail`, `shape_connect`, `shape_diagram_horizontal_flow`, `shape_diagram_vertical_flow`, `shape_diagram_grid`, `shape_diagram_custom`, `shape_group`, `shape_ungroup`, `chart_titles`, `image_alt_text`, `math_insert_latex`, `math_insert_mathml` |

## `two_ways.py` — `KNOWN_FAILURES` (0 entries)

Empty.
