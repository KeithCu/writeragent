# Post-1.0: Upstream LibreOffice and Collabora

## Upstream LibreOffice reports

None is filed as far as the repo shows.

- `getSwRedlines` on a closed document, `SwHistoryBookmark::SetInDoc` null mark, `setString` on a disposed range [2891].
- The ODF store mutating struck paragraphs (F1) and `MoveFromSection` [2911, 2756]. `SwRangeRedline::MoveFromSection` restyles a paragraph struck with its mark and renames bookmarks in struck text on any ODF save [3082].
- Redo of a rejected stacked Delete [2973].
- `odf2xhtml` `countListItem` recursion; fixing it removes the long-list fallback [2762].
- `~SwXRedline` and `SwXRedlineEnumeration` without the SolarMutex [2641, 2873].
- RTL XLSX picture drift in `XclObjAny::WriteFromTo` [2551].
- `RichTextViewPort::setView` should apply `EESelectionMode::Hidden` when the window lacks focus [3152]. If Packet G still aborts in `OutputDevice::Invert` on macOS, capture the Aqua stack and report it [3153].
- `ScImportExport::StartPaste` raises a modal message box on a protected range even under COKit (`impex.cxx:255-263`) [3317].

## Collabora engine rows

Not WriterAgent work; they belong with [`docs/scripting/COLLABORA-STATUS.md`](../scripting/COLLABORA-STATUS.md):

- Round 1: 2732, 2733, 2734, 2743, 2744, 2745, 2746, 2747, 2976, 2981, 2982, 2994, 2995, 3016–3029.
- Round 3: 3170, 3171, 3251, 3252.
- Round 4: 3319, 3320.
