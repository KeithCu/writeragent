# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Random Docling-shaped HTML pages through prepare_html_for_lo_import."""

from __future__ import annotations

import html as html_module
from html.parser import HTMLParser
import random
import re
import sys

import pytest

from plugin.vision.venv.vision_html_export import prepare_html_for_lo_import

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="OCR fuzz tests run on Linux")

_PAGE_COUNT = 200
_WORD_RE = re.compile(r"w\d{3}x\d{4}")
_BLOCK_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "td", "th", "pre", "caption"})
_ODD_BITS = ("é", "ß", "Ω", "日本語", "—", "€", "“q”", "a&b", "x<y", "m>n")
_CURRENCY_TRAPS = ("$12/m^2 to 15$", "$35,934.00", "$9.00 and $4.50")
_TEX_SNIPPETS = (
    ("$$", "$$", r"\frac{w000x9001}{w000x9002}"),
    (r"\[", r"\]", r"\sum_{i=1}^{n} x_i"),
    (r"\(", r"\)", r"\alpha + \beta_2"),
    ("$", "$", r"a_{b} + c^2"),
)


class _BlockTextCollector(HTMLParser):
    """Collect visible text per block element, ignoring <style>, <script>, and <math>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[list[str]] = []
        self._stack: list[list[str]] = []
        self._skip_depth = 0
        self.all_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        low = tag.lower()
        if low in ("style", "script", "math"):
            self._skip_depth += 1
            return
        if low in _BLOCK_TAGS and self._skip_depth == 0:
            self._stack.append([])

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("style", "script", "math"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if low in _BLOCK_TAGS and self._skip_depth == 0 and self._stack:
            self.blocks.append(self._stack.pop())

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        self.all_text.append(data)
        if self._stack:
            self._stack[-1].append(data)

    def finish(self) -> tuple[str, list[str]]:
        while self._stack:
            self.blocks.append(self._stack.pop())
        return " ".join(self.all_text), ["".join(parts) for parts in self.blocks]


def _word_gen(page_idx: int):
    seq = 0

    def _next() -> str:
        nonlocal seq
        tok = f"w{page_idx:03d}x{seq:04d}"
        seq += 1
        return tok

    return _next


def _random_table(rng: random.Random, next_word) -> tuple[str, list[list[str]], list[str]]:
    rows = rng.randint(1, 5)
    cols = rng.randint(1, 5)
    used: set[tuple[int, int]] = set()
    layout = rng.random() < 0.2
    expected_blocks: list[list[str]] = []

    parts: list[str] = ['<table style="border:none">' if layout else "<table>"]
    if rng.random() < 0.3:
        cap = next_word()
        parts.append(f"<caption>{cap}</caption>")
        expected_blocks.append([cap])
    if rng.random() < 0.3:
        parts.append("<colgroup>" + ("<col/>" * cols) + "</colgroup>")

    has_explicit_thead = rng.random() < 0.4
    has_tfoot = not has_explicit_thead and rows >= 2 and rng.random() < 0.2
    tbody_open = False
    literals: list[str] = []

    for r in range(rows):
        is_head = r == 0 and rng.random() < 0.7
        if r == 0 and has_explicit_thead:
            parts.append("<thead>")
        elif r == 1 and has_explicit_thead:
            parts.append("<tbody>")
            tbody_open = True
        elif r == 0 and not has_explicit_thead and not (has_tfoot and r == rows - 1) and rng.random() < 0.5:
            parts.append("<tbody>")
            tbody_open = True
        if has_tfoot and r == rows - 1:
            if tbody_open:
                parts.append("</tbody>")
                tbody_open = False
            parts.append("<tfoot>")

        parts.append("<tr>")
        for c in range(cols):
            if (r, c) in used:
                continue
            max_rs = 1
            while r + max_rs < rows and max_rs < 3 and (r + max_rs, c) not in used:
                max_rs += 1
            rs = rng.randint(1, max_rs) if (max_rs > 1 and rng.random() < 0.3) else 1
            max_cs = 1
            while c + max_cs < cols and max_cs < 3:
                if any((rr, c + max_cs) in used for rr in range(r, r + rs)):
                    break
                max_cs += 1
            cs = rng.randint(1, max_cs) if (max_cs > 1 and rng.random() < 0.3) else 1
            for rr in range(r, r + rs):
                for cc in range(c, c + cs):
                    used.add((rr, cc))
            attrs = ""
            if rs > 1:
                attrs += f' rowspan="{rs}"'
            if cs > 1:
                attrs += f' colspan="{cs}"'
            tag = "th" if is_head else "td"
            cell_words = [next_word() for _ in range(rng.randint(1, 2))]
            expected_blocks.append(cell_words)
            cell_text = " ".join(cell_words)
            roll = rng.random()
            if roll < 0.15:
                trap = rng.choice(_CURRENCY_TRAPS)
                cell_text = f"{cell_text} {trap}"
                literals.append(f"{cell_words[-1]} {trap}")
            elif roll < 0.28:
                odd = rng.choice(_ODD_BITS)
                cell_text = f"{cell_text} {odd}"
                literals.append(f"{cell_words[-1]} {odd}")
            parts.append(f"<{tag}{attrs}>{html_module.escape(cell_text)}</{tag}>")
        parts.append("</tr>")

        if r == 0 and has_explicit_thead:
            parts.append("</thead>")
        if has_tfoot and r == rows - 1:
            parts.append("</tfoot>")

    if tbody_open:
        parts.append("</tbody>")
    parts.append("</table>")
    return "".join(parts), expected_blocks, literals


def _random_paragraph(rng: random.Random, next_word) -> tuple[str, list[str], list[str]]:
    """Return (html, ordered_non_formula_words, literal_must_keep_substrings)."""
    words: list[str] = []
    literals: list[str] = []
    chunks: list[str] = []

    for _ in range(rng.randint(2, 6)):
        kind = rng.choices(
            ("word", "styled", "odd", "currency", "shell", "dollar", "code", "tex"),
            weights=(6, 2, 2, 2, 1, 1, 2, 2),
            k=1,
        )[0]
        if kind == "word":
            w = next_word()
            words.append(w)
            chunks.append(w)
        elif kind == "styled":
            tag = rng.choice(("b", "i", "strong", "em"))
            w = next_word()
            words.append(w)
            chunks.append(f"<{tag}>{w}</{tag}>")
        elif kind == "odd":
            w = next_word()
            odd = rng.choice(_ODD_BITS)
            words.append(w)
            literals.append(f"{w} {odd}")
            chunks.append(f"{w} {html_module.escape(odd)}")
        elif kind == "currency":
            amt = f"${rng.randint(1, 999)},{rng.randint(100, 999)}.{rng.randint(10, 99)}"
            literals.append(amt)
            chunks.append(amt)
        elif kind == "shell":
            w = next_word()
            words.append(w)
            path = f"PATH=$HOME_{w}/bin:$PATH"
            literals.append(path)
            chunks.append(path)
        elif kind == "dollar":
            w = next_word()
            words.append(w)
            chunks.append(f"$ {w}")
        elif kind == "code":
            w = next_word()
            words.append(w)
            snippet = f"{w} $$x^2$$"
            literals.append(snippet)
            chunks.append(f"<code>{html_module.escape(snippet)}</code>")
        else:
            opener, closer, tex = rng.choice(_TEX_SNIPPETS)
            # TeX words inside <math> are excluded from word checks.
            chunks.append(f"{opener}{tex}{closer}")

    attrs = ' style="color: #222;"' if rng.random() < 0.3 else ""
    return f"<p{attrs}>{' '.join(chunks)}</p>", words, literals


def _build_random_page(page_idx: int) -> tuple[str, list[list[str]], list[str]]:
    rng = random.Random(page_idx)
    next_word = _word_gen(page_idx)
    expected_blocks: list[list[str]] = []
    literals: list[str] = []
    body_parts: list[str] = []

    for _ in range(rng.randint(3, 8)):
        kind = rng.choice(("heading", "paragraph", "list", "table", "pre"))
        if kind == "heading":
            level = rng.randint(1, 6)
            words = [next_word() for _ in range(rng.randint(1, 3))]
            attrs = ' style="color: #333;"' if rng.random() < 0.5 else ""
            expected_blocks.append(words)
            heading_text = " ".join(words)
            if rng.random() < 0.25:
                trap = rng.choice(_CURRENCY_TRAPS)
                heading_text = f"{heading_text} {trap}"
                literals.append(f"{words[-1]} {trap}")
            elif rng.random() < 0.25:
                odd = rng.choice(_ODD_BITS)
                heading_text = f"{heading_text} {odd}"
                literals.append(f"{words[-1]} {odd}")
            body_parts.append(f"<h{level}{attrs}>{html_module.escape(heading_text)}</h{level}>")
        elif kind == "paragraph":
            frag, words, lits = _random_paragraph(rng, next_word)
            expected_blocks.append(words)
            literals.extend(lits)
            body_parts.append(frag)
        elif kind == "list":
            tag = rng.choice(("ul", "ol"))
            items: list[str] = []
            for _ in range(rng.randint(1, 4)):
                words = [next_word() for _ in range(rng.randint(1, 3))]
                item_text = " ".join(words)
                if rng.random() < 0.25:
                    trap = rng.choice(_CURRENCY_TRAPS)
                    item_text = f"{item_text} {trap}"
                    literals.append(f"{words[-1]} {trap}")
                elif rng.random() < 0.25:
                    odd = rng.choice(_ODD_BITS)
                    item_text = f"{item_text} {odd}"
                    literals.append(f"{words[-1]} {odd}")
                if rng.random() < 0.3:
                    inner_words = [next_word()]
                    expected_blocks.append(inner_words)
                    expected_blocks.append(words)
                    items.append(
                        f"<li>{html_module.escape(item_text)}<ul><li>{' '.join(inner_words)}</li></ul></li>"
                    )
                else:
                    expected_blocks.append(words)
                    items.append(f"<li>{html_module.escape(item_text)}</li>")
            body_parts.append(f"<{tag}>{''.join(items)}</{tag}>")
        elif kind == "table":
            frag, table_blocks, table_lits = _random_table(rng, next_word)
            expected_blocks.extend(table_blocks)
            literals.extend(table_lits)
            body_parts.append(frag)
        else:
            w1, w2 = next_word(), next_word()
            code_text = f"{w1} $VAR {w2}"
            expected_blocks.append([w1, w2])
            literals.append(code_text)
            body_parts.append(f"<pre><code>{html_module.escape(code_text)}</code></pre>")

    doc = (
        "<!DOCTYPE html><html><head><style>"
        "h1, h2 { color: #123; } p { margin: 0.4em 0; } table { border-collapse: collapse; }"
        "</style></head><body>"
        + "".join(body_parts)
        + "</body></html>"
    )
    return doc, expected_blocks, literals


def _words_in_order(block_text: str, expected: list[str]) -> bool:
    pos = 0
    for word in expected:
        idx = block_text.find(word, pos)
        if idx == -1:
            return False
        pos = idx + len(word)
    return True


def test_random_pages_preserve_words_and_order() -> None:
    pytest.importorskip("css_inline")
    for page_idx in range(_PAGE_COUNT):
        raw_html, expected_blocks, literals = _build_random_page(page_idx)
        out = prepare_html_for_lo_import(raw_html)
        parser = _BlockTextCollector()
        parser.feed(out)
        parser.close()
        all_text, blocks = parser.finish()
        found_words = set(_WORD_RE.findall(all_text))

        for expected in expected_blocks:
            for word in expected:
                assert word in found_words, f"page {page_idx}: lost word {word!r}"
            if len(expected) > 1:
                assert any(
                    _words_in_order(block_text, expected) for block_text in blocks
                ), f"page {page_idx}: words {expected!r} not in order inside any block"

        for lit in literals:
            assert lit in all_text, f"page {page_idx}: lost literal {lit!r}"
