# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for vision HTML export helpers."""

from __future__ import annotations

import re
import sys
import types
from unittest.mock import patch

import pytest

from plugin.vision.venv.vision_html_export import (
    augment_lo_body_paragraph_styles,
    augment_lo_heading_styles,
    augment_lo_table_styles,
    blocks_from_vision_result,
    convert_latex_delimiters_to_mathml,
    finalize_fragment,
    prepare_html_for_lo_import,
    promote_table_header_rows,
    tables_to_html,
)
from plugin.writer.math.html_math_segment import html_fragment_contains_mixed_math


def test_prepare_html_for_lo_import_inlines():
    raw = "<html><head><style>h1 { color: blue; }</style></head><body><h1>Hi</h1></body></html>"
    with patch("css_inline.inline", return_value='<h1 style="color: blue;">Hi</h1>') as mock_inline:
        out = prepare_html_for_lo_import(raw)
    mock_inline.assert_called_once_with(raw)
    assert "style=" in out


def test_prepare_html_for_lo_import_real_css_inline():
    pytest.importorskip("css_inline")
    out = prepare_html_for_lo_import("<style>p{color:red}</style><p>Hi</p>")
    match = re.search(r'<p\s+style="([^"]*)"', out)
    assert match is not None
    assert "color" in match.group(1)
    assert "red" in match.group(1)


def test_prepare_html_for_lo_import_ignores_cssinliner_api(monkeypatch):
    fake = types.ModuleType("css_inline")

    def _refuse(*args, **kwargs):
        raise TypeError("CSSInliner must not be called")

    fake.CSSInliner = _refuse
    fake.inline = lambda html: '<p style="color: red;">Hi</p>'
    monkeypatch.setitem(sys.modules, "css_inline", fake)

    out = prepare_html_for_lo_import("<style>p{color:red}</style><p>Hi</p>")
    assert '<p style="color: red;">Hi</p>' in out


def test_prepare_html_for_lo_import_empty_passthrough():
    assert prepare_html_for_lo_import("") == ""
    assert prepare_html_for_lo_import("   ") == "   "


def test_augment_lo_heading_styles_merges_into_existing_style():
    raw = '<h2 style="color: #333;">Title</h2>'
    out = augment_lo_heading_styles(raw)
    assert "font-weight: bold" in out
    assert "font-size: 14pt" in out
    assert "color: #333" in out


def test_augment_lo_heading_styles_adds_style_when_missing():
    raw = "<h2>Title</h2>"
    out = augment_lo_heading_styles(raw)
    assert 'style="font-size: 14pt; font-weight: bold;"' in out


def test_augment_lo_body_paragraph_styles_bare_p():
    raw = '<p>Body line</p><p class="x">Also bare</p>'
    out = augment_lo_body_paragraph_styles(raw)
    assert "font-family: Arial, sans-serif" in out
    assert out.count("font-family: Arial") == 2


def test_augment_lo_body_paragraph_styles_skips_existing_style():
    raw = '<p style="color: red;">Styled</p><p>Plain</p>'
    out = augment_lo_body_paragraph_styles(raw)
    assert out.count("font-family: Arial") == 1
    assert 'style="color: red;"' in out


def test_prepare_html_for_lo_import_applies_heading_and_body_augment():
    raw = "<html><head><style>h2 { color: blue; } p { margin: 1em; }</style></head><body><h2>Hi</h2><p>there</p></body></html>"
    with patch("css_inline.inline", return_value='<h2 style="color: blue;">Hi</h2><p>there</p>') as mock_inline:
        out = prepare_html_for_lo_import(raw)
    mock_inline.assert_called_once_with(raw)
    assert "font-weight: bold" in out
    assert "font-family: Arial" in out


def test_html_table_from_columns_rows_emits_spans():
    from plugin.vision.venv.vision_html_export import _html_table_from_columns_rows

    html = _html_table_from_columns_rows(
        ["", "2025", "2024"],
        [["ASSETS:", "", ""], ["Cash", "1", "2"]],
        [{"row": 1, "col": 0, "rowspan": 1, "colspan": 3}],
    )
    assert 'colspan="3"' in html
    assert html.count("ASSETS:") == 1
    assert len(re.findall(r"<t[dh]\b", html)) == 7  # 3 header + 1 spanned + 3 cash row
    assert "<thead>" in html
    assert "<tbody>" in html
    assert "ASSETS:" in html[html.index("<tbody>") :]
    assert "ASSETS:" not in html[html.index("<thead>") : html.index("</thead>")]


def test_html_table_from_columns_rows_clamps_huge_spans():
    from plugin.vision.venv.vision_html_export import _html_table_from_columns_rows

    html = _html_table_from_columns_rows(
        ["A", "B"],
        [["1", "2"], ["3", "4"]],
        [
            {"row": 0, "col": 0, "rowspan": 99999, "colspan": 99999},
            {"row": "junk", "col": 0, "rowspan": 1, "colspan": 1},
            {"row": -1, "col": 0, "rowspan": 2, "colspan": 2},
        ],
    )
    # 3 total rows (1 header + 2 body) and 2 cols: rowspan clamped to 3, colspan to 2
    assert 'rowspan="3"' in html
    assert 'colspan="2"' in html
    assert "99999" not in html
    assert "<table" in html


def test_html_table_from_columns_rows_pads_ragged_rows():
    from plugin.vision.venv.vision_html_export import _html_table_from_columns_rows

    html = _html_table_from_columns_rows(["A", "B", "C"], [["1"], ["2", "3"]])
    rows = re.findall(r"<tr>(.*?)</tr>", html)
    assert len(rows) == 3
    assert [len(re.findall(r"<t[dh]\b", row)) for row in rows] == [3, 3, 3]
    assert "<td>1</td><td></td><td></td>" in html
    assert "<td>2</td><td>3</td><td></td>" in html


def test_extension_root_is_three_parents_above_venv_dir(tmp_path, monkeypatch):
    from plugin.vision.venv import vision_html_export as html_export

    fake = tmp_path / "ext" / "plugin" / "vision" / "venv" / "vision_html_export.py"
    fake.parent.mkdir(parents=True)
    monkeypatch.setattr(html_export, "__file__", str(fake))
    assert html_export._extension_root() == str(tmp_path / "ext")


def test_convert_latex_uses_vendored_latex2mathml_when_not_installed(tmp_path, monkeypatch):
    """Vendored copy under the extension root must convert TeX when import fails."""
    import builtins
    import sys

    from plugin.vision.venv import vision_html_export as html_export

    ext = tmp_path / "ext"
    vendor_pkg = ext / "vendor" / "latex2mathml"
    vendor_pkg.mkdir(parents=True)
    (vendor_pkg / "__init__.py").write_text("")
    (vendor_pkg / "converter.py").write_text(
        "def convert(latex, display='inline'):\n"
        "    return '<math display=\"%s\"><mi>x</mi></math>' % display\n"
    )
    parent_pkg = tmp_path / "vendor" / "latex2mathml"
    parent_pkg.mkdir(parents=True)
    (parent_pkg / "__init__.py").write_text("")
    (parent_pkg / "converter.py").write_text(
        "def convert(latex, display='inline'):\n"
        "    raise AssertionError('parent-of-repo latex2mathml must not be used')\n"
    )
    fake = ext / "plugin" / "vision" / "venv" / "vision_html_export.py"
    fake.parent.mkdir(parents=True)
    monkeypatch.setattr(html_export, "__file__", str(fake))

    removed = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name == "latex2mathml" or name.startswith("latex2mathml.")
    }
    vendor = str(ext / "vendor")
    real_import = builtins.__import__

    def guarded(name, globals=None, locals=None, fromlist=(), level=0):
        if (name == "latex2mathml" or str(name).startswith("latex2mathml.")) and vendor not in sys.path:
            raise ImportError("latex2mathml is not installed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded)
    path_before = list(sys.path)
    html_export._import_latex2mathml_convert.cache_clear()
    try:
        out = convert_latex_delimiters_to_mathml("<p>$$x^2$$</p>")
        assert vendor not in sys.path
    finally:
        sys.path[:] = path_before
        for name in list(sys.modules):
            if name == "latex2mathml" or name.startswith("latex2mathml."):
                mod_file = getattr(sys.modules[name], "__file__", "") or ""
                if str(tmp_path) in mod_file:
                    sys.modules.pop(name, None)
        sys.modules.update(removed)
        html_export._import_latex2mathml_convert.cache_clear()

    assert "$$" not in out
    assert '<math display="block">' in out


def test_convert_latex_delimiters_to_mathml_display_and_inline():
    pytest.importorskip("latex2mathml")
    html = "<p>$$E=mc^2$$</p><p>see \\(a+b\\) in text</p>"
    out = convert_latex_delimiters_to_mathml(html)
    assert "$$" not in out
    assert "\\(" not in out
    assert "<math" in out
    assert 'display="block"' in out
    assert 'display="inline"' in out


def test_convert_latex_delimiters_unescapes_entities():
    pytest.importorskip("latex2mathml")
    html = "<p>$a &lt; b^2$</p>"
    out = convert_latex_delimiters_to_mathml(html)
    assert "<math" in out
    assert "&lt;" not in out
    assert "<mi>&</mi>" not in out


def test_convert_latex_delimiters_does_not_pair_across_tags():
    pytest.importorskip("latex2mathml")
    html = "<p>costs $alpha</p><p>and $x^2</p>"
    out = convert_latex_delimiters_to_mathml(html)
    # The '$' must not cross </p><p>
    assert "</p><p>" in out
    assert "<p>costs $alpha</p>" in out


def test_convert_latex_delimiters_skips_code_and_pre():
    pytest.importorskip("latex2mathml")
    html = "<p><code>$x^2$</code> and <pre>$y^2$</pre></p>"
    out = convert_latex_delimiters_to_mathml(html)
    assert "<math" not in out
    assert "<code>$x^2$</code>" in out
    assert "<pre>$y^2$</pre>" in out


def test_convert_latex_delimiters_failed_double_dollar_emits_both_dollars():
    # If $$ conversion fails, both $$ must be emitted without pairing subsequent single $
    with patch("plugin.vision.venv.vision_html_export._latex_to_math_element", return_value=None):
        html = "<p>$$unconvertible$$ then $foo then $bar</p>"
        out = convert_latex_delimiters_to_mathml(html)
    assert "$$unconvertible$$" in out
    # Second $ of $$ must not have consumed $foo as inline math
    assert "$foo" in out


def test_convert_latex_delimiters_skips_currency_dollars():
    html = "<td>$ 35,934</td><td>$9.00</td>"
    out = convert_latex_delimiters_to_mathml(html)
    assert "$ 35,934" in out
    assert "$9.00" in out
    assert "<math" not in out


def test_convert_latex_delimiters_skips_shell_paths_keeps_inline_math():
    pytest.importorskip("latex2mathml")
    shell_path = convert_latex_delimiters_to_mathml("<p>PATH=$HOME_DIR/bin:$PATH</p>")
    assert shell_path == "<p>PATH=&#36;HOME_DIR/bin:$PATH</p>"
    assert not html_fragment_contains_mixed_math(shell_path)
    assert convert_latex_delimiters_to_mathml("<p>cp $SRC_DIR/a $DST_DIR/b</p>") == "<p>cp $SRC_DIR/a $DST_DIR/b</p>"
    assert convert_latex_delimiters_to_mathml("<p>$ x^2$</p>") == "<p>$ x^2$</p>"
    assert convert_latex_delimiters_to_mathml("<p>$x^2 $</p>") == "<p>$x^2 $</p>"
    assert convert_latex_delimiters_to_mathml("<p>$x^2$a $x^2$2 $x^2$_ $x^2${</p>") == "<p>&#36;x^2$a &#36;x^2$2 &#36;x^2$_ &#36;x^2${</p>"
    cjk = convert_latex_delimiters_to_mathml("<p>设$x^2$为变量</p>")
    assert "<math" in cjk
    assert 'display="inline"' in cjk
    assert "$" not in cjk
    out = convert_latex_delimiters_to_mathml("<p>so $x_{i}^2$ here</p>")
    assert "<math" in out
    assert 'display="inline"' in out
    assert "$" not in out
    axis = convert_latex_delimiters_to_mathml("<p>$x^2$-axis</p>")
    assert "<math" in axis
    assert "-axis" in axis


def test_convert_latex_delimiters_leaves_existing_mathml():
    html = '<p><math display="block"><mi>x</mi></math></p>'
    assert convert_latex_delimiters_to_mathml(html) == html


def test_augment_lo_table_styles_adds_border_and_header_chrome():
    raw = "<table><tr><th>Year</th></tr><tr><td>1</td></tr></table>"
    out = augment_lo_table_styles(raw)
    assert 'border="1"' in out
    assert "border-collapse: collapse" in out
    assert "1px solid #ccc" in out
    assert "background-color: #f0f0f0" in out
    assert "font-weight: bold" in out


def test_augment_lo_table_styles_skips_layout_tables():
    raw = (
        '<table style="width:100%;border:none;border-collapse:collapse;">'
        '<tr><td style="border:none;">Left</td>'
        '<td style="border:none;">Right</td></tr></table>'
    )
    out = augment_lo_table_styles(raw)
    assert 'border="1"' not in out
    assert "background-color: #f0f0f0" not in out
    assert "border:none" in out


def test_promote_table_header_rows_wraps_first_th_row_only():
    raw = (
        "<table><tbody>"
        "<tr><td></td><th>2025</th><th>2024</th></tr>"
        '<tr><th colspan="3">ASSETS:</th></tr>'
        "<tr><th>Cash</th><td>1</td><td>2</td></tr>"
        "</tbody></table>"
    )
    out = promote_table_header_rows(raw)
    assert "<thead>" in out
    header = out[out.index("<thead>") : out.index("</thead>")]
    body = out[out.index("<tbody>") :]
    assert "2025" in header
    assert "ASSETS:" not in header
    assert "ASSETS:" in body
    assert len(re.findall(r"<th\b", header)) == 3  # empty corner td promoted to th


def test_promote_table_header_rows_caption_and_colgroup():
    raw = (
        "<table>"
        "<caption>Inventory Summary</caption>"
        '<colgroup><col style="width:50%"><col style="width:50%"></colgroup>'
        "<tbody>"
        "<tr><th>Item</th><th>Qty</th></tr>"
        "<tr><td>Pen</td><td>5</td></tr>"
        "</tbody></table>"
    )
    out = promote_table_header_rows(raw)
    assert "<caption>Inventory Summary</caption>" in out
    assert "<colgroup>" in out
    # Caption and colgroup must precede thead
    caption_pos = out.index("<caption>")
    colgroup_pos = out.index("<colgroup>")
    thead_pos = out.index("<thead>")
    tbody_pos = out.index("<tbody>")
    assert caption_pos < colgroup_pos < thead_pos < tbody_pos
    assert "<thead><tr><th>Item</th><th>Qty</th></tr></thead>" in out
    assert "<tbody><tr><td>Pen</td><td>5</td></tr></tbody>" in out


def test_promote_table_header_rows_skips_complex_tbody_or_tfoot():
    # When tfoot or multiple tbodys are present, table must not be rewritten into broken markup
    raw = (
        "<table><tbody>"
        "<tr><th>Item</th></tr>"
        "<tr><td>Pen</td></tr>"
        "</tbody><tfoot><tr><td>Total</td></tr></tfoot></table>"
    )
    out = promote_table_header_rows(raw)
    assert out == raw


def test_promote_table_header_rows_skips_layout_tables():
    raw = '<table style="width:100%;border:none;"><tr><td>Left</td><td>Right</td></tr></table>'
    out = promote_table_header_rows(raw)
    assert "<thead>" not in out


def test_prepare_html_for_lo_import_applies_table_and_math_augment():
    raw = "<html><body><p>$$x^2$$</p><table><tr><th>A</th></tr><tr><td>1</td></tr></table></body></html>"
    with patch("css_inline.inline", return_value="<p>$$x^2$$</p><table><tr><th>A</th></tr><tr><td>1</td></tr></table>") as mock_inline:
        out = prepare_html_for_lo_import(raw)
    mock_inline.assert_called_once_with(raw)
    assert "<math" in out
    assert 'border="1"' in out
    assert "<thead>" in out
    assert "background-color: #f0f0f0" in out


def test_public_fragment_and_table_helpers():
    assert blocks_from_vision_result({"regions": [{"text": "Hello", "box": [1, 2, 3, 4]}, {"text": "  "}]}) == [
        {"type": "text", "text": "Hello", "box": [1, 2, 3, 4]},
    ]
    tables = tables_to_html([{"columns": ["A"], "rows": [["1"]]}])
    assert len(tables) == 1
    assert "<th>A</th>" in tables[0]
    assert "<td>1</td>" in tables[0]
    assert "<p>" not in tables[0]

    truncated = tables_to_html([{"columns": ["A"], "rows": [["1"]], "truncated": True, "total_rows": 201}])
    assert len(truncated) == 1
    assert "</table>" in truncated[0]
    assert "201 total" in truncated[0].split("</table>", 1)[1]

    truncated_no_total = tables_to_html([{"columns": ["A"], "rows": [["1"]], "truncated": True}])
    assert len(truncated_no_total) == 1
    assert truncated_no_total[0].split("</table>", 1)[1] == "<p>(truncated)</p>"

    untruncated = tables_to_html([{"columns": ["A"], "rows": [["1"]], "truncated": False, "total_rows": 201}])
    assert len(untruncated) == 1
    assert "<p>" not in untruncated[0]
    assert finalize_fragment(["", "   "]) == ""
    with patch("css_inline.inline", side_effect=lambda html: html):
        out = finalize_fragment(["<p>Hi</p>"])
    assert "<p " in out and "Hi</p>" in out


def test_block_to_html_public_api():
    from plugin.vision.venv.vision_html_export import block_to_html

    assert block_to_html({"type": "section_header", "text": "Intro"}) == "<h2>Intro</h2>"
    assert block_to_html({"type": "text", "text": "Body"}) == "<p>Body</p>"
    assert block_to_html({"type": "text", "text": "  "}) == ""
