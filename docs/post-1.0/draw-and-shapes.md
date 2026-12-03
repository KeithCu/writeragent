# Post-1.0: Draw and shapes

Deferred Draw, Impress, and shape/frame geometry items from the Nov 24 (`1124f`) and Nov 28–30 triage rounds.

- Vertical align/distribute still compares coordinates from mixed anchor frames (inline vs page, and so on) (`FU-GROUPED-SHAPES-3`).
- Geometry on Writer `FrameShape` entries still raises a raw LibreOffice error, including for an inline picture edited with `x` or a negative width, because `getPosition()` runs before the new check (`FU-GROUPED-SHAPES-3`).
- The partial-group warning should also name mark-protected objects and objects on another page (`FU-GROUPED-SHAPES-3`).
- Merge the three near-copy rows in `docs/writer/reviewable-agent-edits.md` (`FU-GROUPED-SHAPES-3`).
- `DrawBridge.get_active_page_index` reports 0 on a total miss and now also says "the user's page 1"; report a miss instead (`FU-CLEANUP-8`).
- Draw and Impress prompts have no "say page N+1" rule [2548].
- Move the `com.sun.star…` imports in `calc/analysis.py` and `draw/transform_engine.py` once those areas are un-parked [3247]; the `transform_engine.py:435` undo title is parked with them [3225].
