# CJK ruby (furigana) read and write

Ruby in Writer is **not** a text field. `field_list` stays 0; `TextField.Ruby` is unregistered. The model is:

- `TextPortionType="Ruby"` start/end marks
- Start mark carries `RubyText`, `RubyPosition`, `RubyAdjust`, `RubyCharStyleName` and has empty `getString()`
- Base is a normal `Text` run
- Paragraph `getString()` is **base only** (`漢字です` when the reading is `かんじ`)

Surgical edit already treats Ruby as offset-unsafe (`surgical_replace.py`). Leave that path alone.

## Read (`get_content`)

| Path | What went wrong | Fix |
|------|-----------------|-----|
| Full | `XHTML Writer File` has no `text:ruby` rule. Children concatenate: `漢字かんじです`. FODT keeps `<text:ruby>`. | Walk source portions; rewrite to `<ruby>漢字<rt>かんじ</rt></ruby>`. Skip the walk when FODT has no `<text:ruby`. |
| Range / selection | Temp-doc copy paints visible Text runs. Ruby marks are empty; `RubyText` on the Text run is `None`. Reading disappeared. | Same rewrite from source spans in the copied window. |

## Write (`apply_content`)

StarWriter HTML import concatenates ruby children (`前漢字かんじ後`, no Ruby portions). Before import, `<ruby>…<rt>…</rt></ruby>` is replaced by a `[[WA-RUBY:<nonce>:<i>]]` placeholder before the **base** (`ruby_placeholders`). The ruby placeholder pass runs after the field, empty-paragraph, line-break, and tab token passes so the saved base matches the document text at `_place_ruby` time. Because the reading is captured after those passes too, `_place_ruby` turns tab tokens in it back into tabs and drops held-break tokens before setting `RubyText`. After import, `field_restore.find_tokens` locates each token (in body, table cells, or frames), deletes it, and sets `RubyText` / `RubyPosition` / `RubyAdjust` / `RubyCharStyleName` on the following base characters (`_place_ruby`).

```html
<p>前<ruby>漢字<rt>かんじ</rt></ruby>後</p>
```

becomes body `前漢字後` with Ruby marks, and a later get emits `<ruby>/<rt>` again. The import sets `RubyPosition` from the last `ruby-position` declaration (`over` 0, `under` 1, `inter-character` 2); `RubyIsAbove` is a view of the same field, so it is not written. When a token is not found or its following text does not match the base, the mismatch is logged and the base stays plain.

Format-preserving (plain-text) replace of the base does not drop existing ruby: `setString` is skipped when characters match, so the Ruby portions stay.

## Limitations

- **Frames and footnotes:** read walks body paragraphs and table cells only; ruby inside text frames or footnotes is not rewritten to `<ruby>` on read.
- **Alignment and reading style:** write maps the last `ruby-align` declaration to `RubyAdjust` (`left`/`start` 0, `center` 1, `right`/`end` 2, `space-between` 3, `space-around` 4) and `data-lo-ruby-style` to `RubyCharStyleName`.
- **Supported HTML shape:** only single-`<rt>` `<ruby>base<rt>reading</rt></ruby>` is converted; multiple `<rt>` pairs, `<rb>`/`<rtc>`, and nested `<ruby>` are not parsed into separate ruby spans (SCRIPTS-04 [3564]).
- **Post-1.0 / deferred items:**
  - One span per base and `<rt>` pair, and `<rb>` / `<rtc>` handling (SCRIPTS-04) [3564].
  - Count ruby annotations per instance [3551].
  - Limit the ruby attribute regexes to the `style` attribute [3623]; ruby in an attribute value is not covered by the astral marker [3608].
  - Ruby as one fixed span, low value for contracts [4384].
  - Tokens leaking into `RubyText`: a tab or field span inside `<rt>` [4767, 4790], field and math tokens [4810], a bookmark inside a ruby base [4791].

## Unchanged / out of scope

- **Search / `getString()`:** reading is not in the paragraph string. `search` matches `漢字`, not `かんじ`.
- **`field_insert(Ruby)`:** wrong model — do not add it.
- **Specialized ruby tool:** not added. Write lives in `apply_content` / `html_import`.

Code: [`plugin/writer/html_ruby.py`](../../plugin/writer/html_ruby.py). Tests: [`tests/writer/test_html_export.py`](../../tests/writer/test_html_export.py), [`tests/writer/test_html_export_uno.py`](../../tests/writer/test_html_export_uno.py), [`tests/writer/test_html_import.py`](../../tests/writer/test_html_import.py), [`tests/writer/test_html_import_uno.py`](../../tests/writer/test_html_import_uno.py).
