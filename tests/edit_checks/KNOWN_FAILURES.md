# Edit-check known failures (classified)

Classification of every entry in the `KNOWN_FAILURES` tables in `tests/edit_checks/` (DO-NOW-1227 D20).
No product bugs are fixed and no upstream issues are filed here; this table sorts the existing entries so follow-up work can pick them up directly.

Categories:
- **Product bug**: WriterAgent behavior under `plugin/` to fix.
- **Documented limit**: intentional behavior or trade-off already documented in code/design.
- **LibreOffice / upstream**: LibreOffice core or UNO behavior (file:function cited where verified).
- **.docx-only**: `.docx` save/reload difference only; set aside because `.odt` is the native format.
- **.xlsx-only**: `.xlsx` save/reload difference only; set aside because `.ods` is the native format.
- **Needs format split**: `object_actions.py` groups native ODF and OOXML `save` diffs together without recording which format failed.

## Summary

| Table | Total | Product bug | Documented limit | LibreOffice / upstream | .docx-only / .xlsx-only | Needs format split / ODF triage |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `writer_actions.py` `KNOWN_FAILURES` | 69 | 4 | 2 | 21 | 42 (`.docx`) | 0 |
| `calc_actions.py` `CALC_KNOWN_FAILURES` | 4 | 0 | 1 | 2 | 1 (`.xlsx`) | 0 |
| `impress_actions.py` `IMPRESS_KNOWN_FAILURES` (LO `< 26.8` gated) | 4 | 0 | 0 | 4 | 0 | 0 |
| `impress_actions.py` `DRAW_KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 | 0 |
| `two_ways.py` `KNOWN_FAILURES` | 0 | 0 | 0 | 0 | 0 | 0 |
| `object_actions.py` `KNOWN_FAILURES` (non-`save`) | 28 | 25 | 0 | 3 | 0 | 0 |
| `object_actions.py` `KNOWN_FAILURES` (`save`) | 78 | 0 | 0 | 0 | 0 | 73 split + 5 `.odg` |
| **Total** | **183** | **29** | **3** | **30** | **43** | **78** |

## `writer_actions.py` — `KNOWN_FAILURES` (69 entries)

### Non-`.docx` entries (27)

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `set a formula cell` | `undo` | LibreOffice / upstream | `sw_setString` (`sw/source/core/unocore/unotbl.cxx:680-694`) clears `RES_BOXATR_FORMULA`/`RES_BOXATR_VALUE` under `LockModify()` without undo. |
| `apply a paragraph style to the whole document` | `undo` | LibreOffice / upstream | `SwUnoCursorHelper::SetCursorPropertyValue` (`sw/source/core/unocore/unoobj.cxx:494`) writes `NumberingLevel` via `SetAttrListLevel` without an undo action (see `plugin/writer/style_apply.py:142-147`). |
| `apply Text body to the whole document` | `undo` | LibreOffice / upstream | Same `NumberingLevel` non-undoable write path (`sw/source/core/unocore/unoobj.cxx:494`). |
| `create a conditional paragraph style` | `undo` | Product bug | `style_create` wraps `insertByName` + `ParaStyleConditions` in `UndoStepOrRollback` (`plugin/writer/styles.py:856-867`) yet records three undo steps. |
| `clone a page style with its headers` | `undo` | LibreOffice / upstream | `SwXPageStyle::SetPropertyValues_Impl` calls `DelAllUndoObj()` (`sw/source/core/unocore/unostyle.cxx:3176`, i64460), clearing the undo stack. |
| `import styles and overwrite` | `undo` | LibreOffice / upstream | `SwReader::Read` (`sw/source/filter/basflt/shellio.cxx:146-163`) disables undo during style import; `style_import` warns (`plugin/writer/styles.py:1051-1060`). Also check why undo drops `HyperLinkURL` and changes Heading 1 `CharColor`. |
| `import only missing styles` | `undo` | LibreOffice / upstream | Same `SwReader::Read` non-undoable import path; `style_import` warns undo does not revert imported styles (side effect on `HyperLinkURL` worth checking). |
| `import page styles` | `undo` | LibreOffice / upstream | `SwReader::Read` calls `DelAllUndoObj()` when `load_page` is True (`plugin/writer/styles.py:1046-1058`), emptying the undo stack. |
| `import frame styles` | `undo` | LibreOffice / upstream | Same `SwReader::Read` non-undoable import path (side effect on `HyperLinkURL` worth checking). |
| `import list styles` | `undo` | LibreOffice / upstream | Same `SwReader::Read` non-undoable import path (side effect on `HyperLinkURL` worth checking). |
| `set the page size` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (`sw/source/core/unocore/unostyle.cxx:3176`, i64460). |
| `set the page margins` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `switch a footer off` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `switch a footer on` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `stop sharing a header or footer` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the header or footer height` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the page background` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the page numbering` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `set the page columns` | `undo` | LibreOffice / upstream | Page-style write calls `DelAllUndoObj()` (i64460). |
| `add a watermark` | `undo` | LibreOffice / upstream | `page_set_watermark` triggers `SwXPageStyle::SetPropertyValues_Impl` -> `DelAllUndoObj()` (i64460; see `plugin/writer/watermark.py:344-345`). |
| `change the watermark` | `undo` | LibreOffice / upstream | Same `DelAllUndoObj()` behavior on page-style write (i64460). |
| `remove the watermark` | `undo` | LibreOffice / upstream | Same `DelAllUndoObj()` behavior on page-style write (i64460). |
| `clean up heading bookmarks` | `undo` | Documented limit | By design: `cleanup_mcp_bookmarks` runs inside `_untracked`, which locks undo (`plugin/writer/specialized/bookmarks.py:351-354`). |
| `delete a comment thread by name` | `undo` | Product bug | Undoing deletion of a comment beside a threaded reply alters the text marked by the reply's parent. |
| `delete comments by author` | `undo` | Product bug | Same undo defect when the selected author has a threaded reply beside another comment. |
| `create a section over a selection` | `undo` | Product bug | Undoing `section_create` loses the text marked by a comment (depends on the drawn paragraph). |
| `rewrite one paragraph` | `landed` | Documented limit | HTML carries RGB values only, so rewriting a paragraph from exported HTML converts a theme color into a fixed RGB color. |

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
| `write_over_2000_cells` | `undo` | Documented limit | Above 2,000 changed cells, `write_range` intentionally chooses `setDataArray` for speed over the empty-cell undo quirk (`plugin/calc/manipulator.py:2358-2360`). |
| `pivot_create_page_fields` | `save` | `.xlsx`-only | `page_filters` are dropped on `.xlsx` export/reload; set aside from native `.ods` behavior. |
| `pivot_refresh` | `undo` | LibreOffice / upstream | `ScDBDocFunc::RefreshPivotTables` (`sc/source/ui/docshell/dbdocfun.cxx:1962`) is intentionally not undoable in Calc because it mutates the pivot cache. |
| `sheet_delete` | `undo` | LibreOffice / upstream | `ScDocument::DeleteTab` removes pivot tables (`sc/source/core/data/document.cxx:688`), and `ScUndoDeleteTab::Undo` (`sc/source/ui/undo/undotab.cxx:384-455`) never restores `ScDPCollection`. |

## `impress_actions.py` (0 static, 4 version-gated for LO `< 26.8`)

`IMPRESS_KNOWN_FAILURES` and `DRAW_KNOWN_FAILURES` are both empty. `impress_known_failures_for_version` adds 4 entries on LibreOffice `< 26.8`:

| Action | Check | Category | One-line reason |
| --- | --- | --- | --- |
| `slide_delete` | `undo` | LibreOffice / upstream | `SdrObject::MakeNameUnique` renames shapes after the first on slide-delete undo on LO `< 26.8` (fixed in LO commit `9cab0b1bc03e`). |
| `slide_move_earlier` | `landed` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug during `SdrModel::MovePage` on LO `< 26.8`. |
| `slide_move_earlier` | `neighbours` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug during `SdrModel::MovePage` on LO `< 26.8`. |
| `slide_move_earlier` | `undo` | LibreOffice / upstream | Same `SdrObject::MakeNameUnique` rename bug leaves shapes renamed after undo on LO `< 26.8`. |

## `object_actions.py` — `KNOWN_FAILURES` (106 entries)

Note: `shape_group` no longer has a duplicate-undo entry; it wraps grouping in `UndoStepOrRollback` (`plugin/draw/shapes.py:2373`) and currently fails `landed` in Writer instead.

### Non-`save` entries (28)

| Apps | Action(s) | Check | Category | One-line reason |
| --- | --- | --- | --- | --- |
| writer, calc, impress, draw (4) | `shape_create_connector` | `landed` | Product bug | `shape_upsert` sets `Position`/`Size` on a `ConnectorShape` without `StartPosition`/`EndPosition`, leaving width/height zero (`svdoedge.cxx:2336-2363`). |
| writer (1) | `shape_group` | `landed` | Product bug | Writer `shape_group` does not leave the expected group/member state after grouping. |
| writer (2) | `image_anchor`, `image_alignment` | `neighbours` | Product bug | Re-anchoring via `image_set_properties` (`plugin/writer/images/images.py:1048-1061`) moves the picture to the top of the stacking order. |
| writer, calc, impress, draw (4) | `shape_many_fail` | `refused` | Product bug | `shape_upsert_many` forwards `res["code"]` (`plugin/draw/shapes.py:2966`), which is generic `TOOL_EXECUTION_ERROR` instead of a specific missing-shape code. |
| writer (2) | `shape_edit_end_points`, `shape_edit_flip` | `undo` | Product bug | Writer undo does not restore the prior shape state after editing endpoints or flipping. |
| writer (1) | `chart_delete` | `undo` | LibreOffice / upstream | `WriterEmbeds.remove` calls `ref.host.dispose()` because page-anchored charts have no anchor range (`SwXFrame::getSwAnchor`; `plugin/calc/charts.py:1310-1313`). |
| writer (1) | `image_delete` | `undo` | LibreOffice / upstream | `delete_graphic` calls `graphic.dispose()` because page-anchored pictures have no anchor range (`SwXFrame::getSwAnchor`; `plugin/doc/visual_helpers.py:776-779`). |
| writer (2) | `image_anchor`, `image_alignment` | `undo` | Product bug | Writer undo after `image_set_properties` re-anchoring/alignment does not restore the prior state. |
| calc (1) | `form_create_many` | `neighbours` | Product bug | Calc `form_create` modifies more than its target. |
| calc (1) | `chart_delete` | `undo` | LibreOffice / upstream | `ScChartsObj::removeByName` (`sc/source/ui/unoobj/chartuno.cxx:269-285`) drops the chart listener and only records `SdrUndoDelObj`. |
| calc (1) | `form_create_many` | `undo` | Product bug | Calc `form_create` undo leaves the new controls in place despite `record_inserts=True` (`plugin/writer/specialized/forms.py:324-327, 720`). |
| impress, draw (4) | `shape_fill_textboxes`, `shape_fill_control` | `undo` | Product bug | `shape_fill_fields` wraps edits in `WriterCompoundUndo` (`plugin/draw/field_fill.py:270`) yet records no undo step. |
| impress, draw (4) | `math_insert_latex`, `math_insert_mathml` | `undo` | Product bug | `math_insert` calls `add_shape_insert_undo` (`plugin/draw/math_insert.py:199`), yet undo leaves the new OLE math shape in place. |

### `save` entries (78)

| App | Count | Format scope | Category | Actions |
| --- | ---: | --- | --- | --- |
| writer | 23 | `.odt` and `.docx` (`writer.py:1635`) | Needs format split | `shape_create_preset`, `shape_create_textbox`, `shape_create_line`, `shape_create_connector`, `shape_create_polygon`, `shape_edit_text`, `shape_edit_arrowheads`, `shape_edit_flip`, `shape_many_create`, `shape_many_mixed`, `shape_connect`, `shape_diagram_horizontal_flow`, `shape_diagram_vertical_flow`, `shape_diagram_grid`, `shape_diagram_custom`, `shape_group`, `shape_ungroup`, `shape_delete_on_page`, `shape_delete_list`, `shape_delete_pattern`, `frame_insert_page`, `frame_insert_in_frame`, `form_create_one` |
| calc | 23 | `.ods` and `.xlsx` (`calc.py:1473`) | Needs format split | `shape_create_preset`, `shape_create_textbox`, `shape_create_connector`, `shape_create_polygon`, `shape_edit_flip`, `shape_stack_back`, `shape_rename`, `shape_many_create`, `shape_many_mixed`, `shape_connect`, `shape_diagram_horizontal_flow`, `shape_diagram_vertical_flow`, `shape_diagram_grid`, `shape_diagram_custom`, `shape_group`, `shape_ungroup`, `chart_create`, `image_insert_page`, `form_create_one`, `form_create_many`, `form_edit_rename`, `form_edit_place_size`, `form_delete` |
| impress | 27 | `.odp` and `.pptx` (`impress.py:1035`) | Needs format split | `shape_create_preset`, `shape_create_textbox`, `shape_create_line`, `shape_create_connector`, `shape_create_polygon`, `shape_edit_end_points`, `shape_edit_text`, `shape_edit_fill`, `shape_edit_outline`, `shape_edit_font`, `shape_edit_flip`, `shape_stack_back`, `shape_stack_front`, `shape_many_create`, `shape_many_mixed`, `shape_many_fail`, `shape_connect`, `shape_diagram_horizontal_flow`, `shape_diagram_vertical_flow`, `shape_diagram_grid`, `shape_diagram_custom`, `shape_group`, `shape_ungroup`, `chart_titles`, `image_alt_text`, `math_insert_latex`, `math_insert_mathml` |
| draw | 5 | `.odg` only (`impress.py:1047`) | Needs `.odg` diff triage (non-OOXML) | `shape_create_connector`, `shape_edit_fill`, `shape_edit_outline`, `shape_many_mixed`, `shape_many_fail` |

## `two_ways.py` — `KNOWN_FAILURES` (0 entries)

Empty.
