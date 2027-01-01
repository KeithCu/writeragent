# LibreHarper spell checker

LibreOffice sends sentences to a grammar checker (`XProofreader`) only from Writer's body text, tables, headers, footers and notes. Cells, slides, drawings, text frames and comments get the spell checkers alone, one word at a time. LibreHarper registers one (`XSpellChecker`), so Harper's spelling works there too.

| File | What it does |
|------|--------------|
| [`harper_spellchecker.py`](../../plugin/writer/locale/harper_spellchecker.py) | The UNO service |
| [`harper_words.py`](../../plugin/writer/locale/harper_words.py) | Queue, cache and waiting between LibreOffice's calls and harper-ls |

harper-ls lints documents, so a worker sends it the waiting words together, one word per paragraph. Only the `SpellCheck` rule counts. A typo Harper reports under another rule ("teh" is `The`) is found by the grammar checker only.

## LibreOffice behavior the code depends on

- **One answer.** Calc, Impress and Draw do not ask about a word again until the text changes (`ImpEditEngine::DoOnlineSpelling`, `editeng/source/editeng/impedit4.cxx`). Only Writer listens to `SPELL_CORRECT_WORDS_AGAIN` (`sw/source/uibase/uno/dlelstnr.cxx`). So the main thread waits for a new word. That usually takes about 1 ms. The waiting is limited in total: 5 s while harper-ls starts, later 2 s that grow back at 0.2 s per second, and at most 1 s for one word. A stuck harper-ls therefore does not hold LibreOffice for long.
- **SolarMutex.** The main thread holds it while it waits, so the worker must not call UNO.
- **Phrases.** After a wrong word Writer asks about that word together with its neighbors, in case a dictionary has the phrase (`SwTextFrame::AutoSpell_`, `sw/source/core/txtnode/txtedt.cxx`). "Correct" would take the underline off the wrong word, so the answer for text with a space is always "wrong".
- **One yes is enough.** LibreOffice accepts a word when any configured spell checker does (`SpellCheckerDispatcher::isValid_Impl`, `linguistic/source/spelldsp.cxx`). With Hunspell on as well, only words that both reject are underlined.
- **Updates.** LibreOffice adds a newly installed spell checker to the configured ones. A user who wants one of them alone turns the other off for the language under **Writing Aids**.

Where a language has a spell checker, LibreHarper's proofreader leaves the spelling findings out, so Writer does not underline a misspelling twice.
