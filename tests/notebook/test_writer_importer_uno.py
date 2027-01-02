# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Live Writer smoke: Jupyter import + run on the small NumPy fixture.

Imports via ``import_ipynb_to_writer`` (same engine as File → Open).

A sandbox ``Forbidden access to dunder attribute`` / ``__version__`` deny is a
hard failure (PR 453 treated that as a clean error).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from unittest.mock import patch

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import current_office, native_test
from plugin.tests.testing_utils import with_native_doc
from tests.harness.uno_profile_config import repo_venv_in_profile
from tests.notebook.notebook_uno_helpers import (
    anchor_paragraph_string as _anchor_paragraph_string,
    draw_control_names as _draw_control_names,
    output_text_for_cell as _output_text_for_cell,
    paragraphs as _paragraphs,
)

_SMALL_IPYNB = (
    Path(__file__).resolve().parents[1] / "fixtures" / "introduction-to-numpy-small.ipynb"
)
_MEDIUM_IPYNB = (
    Path(__file__).resolve().parents[1] / "fixtures" / "introduction-to-numpy-medium.ipynb"
)
_HTML_IMG_IPYNB = (
    Path(__file__).resolve().parents[1] / "fixtures" / "html-img-and-md-link.ipynb"
)
_HEADINGS = (
    ("A Small Introduction to NumPy", 1),
    ("1. Creating Arrays", 2),
    ("2. Array Operations", 2),
)


def _capture_msgbox(store: list):
    def _capture(ctx, title, message, *, box_type=1):
        store.append((str(title), str(message), box_type))

    return _capture


def _paragraphs_with_numbering(doc) -> list[tuple[str, str, str, int]]:
    """(ParaStyleName, NumberingStyleName, text, NumberingLevel) for leftover-list leak checks."""
    out: list[tuple[str, str, str, int]] = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        try:
            if hasattr(el, "supportsService") and not el.supportsService("com.sun.star.text.Paragraph"):
                continue
            style = str(el.getPropertyValue("ParaStyleName") or "")
            numbering = str(el.getPropertyValue("NumberingStyleName") or "")
            text = str(el.getString() or "")
            try:
                level = int(el.getPropertyValue("NumberingLevel") or 0)
            except Exception:
                level = 0
        except Exception:
            continue
        out.append((style, numbering, text, level))
    return out


def _is_leftover_list_numbering(numbering: str) -> bool:
    """True when NumberingStyleName is a list style, not heading Outline.

    Heading 2 keeps chapter ``Outline`` from the paragraph style. That is not
    leftover ``insertDocumentFromURL`` list NumberingRules.
    """
    name = (numbering or "").strip()
    if not name:
        return False
    lowered = name.lower()
    if "outline" in lowered:
        return False
    return True


def _style_is_heading(style: str, level: int) -> bool:
    compact = (style or "").lower().replace(" ", "")
    return compact == f"heading{level}"


def _run_blob(result, output: str) -> str:
    return "\n".join(part for part in (result.status, result.message, output) if part)


def _is_dunder_version_forbid(blob: str) -> bool:
    """True when the sandbox still denies ``np.__version__`` (PR 453 hid this as a clean error)."""
    text = blob or ""
    if "Forbidden access to dunder attribute" in text:
        return True
    # InterpreterError text is ``Forbidden access to dunder attribute: __version__``.
    return "Forbidden" in text and "__version__" in text


def _graphic_count(doc) -> int:
    try:
        objs = doc.getGraphicObjects()
        return int(objs.getCount())
    except Exception:
        pass
    n = 0
    try:
        dp = doc.getDrawPage()
        for i in range(dp.getCount()):
            shape = dp.getByIndex(i)
            try:
                st = str(shape.getShapeType() or "")
            except Exception:
                continue
            if "Graphic" in st:
                n += 1
    except Exception:
        return n
    return n


def _hyperlink_urls(doc) -> list[str]:
    urls: list[str] = []
    enum = doc.getText().createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        try:
            if hasattr(el, "supportsService") and not el.supportsService("com.sun.star.text.Paragraph"):
                continue
            portions = el.createEnumeration()
        except Exception:
            continue
        while enum_has_more(portions):
            portion = portions.nextElement()
            try:
                url = str(portion.getPropertyValue("HyperLinkURL") or "")
            except Exception:
                url = ""
            if url:
                urls.append(url)
    try:
        fields = doc.getTextFields().createEnumeration()
        while enum_has_more(fields):
            field = fields.nextElement()
            try:
                url = str(field.getPropertyValue("URL") or "")
            except Exception:
                url = ""
            if url:
                urls.append(url)
    except Exception:
        pass
    return urls


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_debug_menu_import_html_img_and_markdown_link(ctx, doc):
    """Relative HTML <img> embeds; [text](url) is a hyperlink; mixed cell keeps markdown."""
    assert _HTML_IMG_IPYNB.is_file(), f"missing fixture {_HTML_IMG_IPYNB}"
    img = _HTML_IMG_IPYNB.resolve().parents[1] / "images" / "numpy-anatomy-of-an-array-updated.png"
    assert img.is_file(), f"missing {img}"

    from plugin.framework.vcl_pumping import process_events_to_idle
    from plugin.notebook.writer_importer import import_ipynb_to_writer

    stats = import_ipynb_to_writer(doc, str(_HTML_IMG_IPYNB), ctx=ctx)
    process_events_to_idle(ctx)
    assert stats.get("cells", 0) >= 1

    body = doc.getText().getString() or ""
    assert "What is NumPy?" in body
    assert "Anatomy of an array" in body
    assert "## What is NumPy?" not in body
    assert "### Anatomy" not in body
    assert "[NumPy](" not in body
    assert "**Array**" not in body
    assert "NumPy" in body
    assert "Array" in body

    paras = _paragraphs(doc)
    anatomy = [(s, t) for s, t in paras if "Anatomy of an array" in t]
    assert anatomy, f"Anatomy heading missing: {paras!r}"
    assert not anatomy[0][1].lstrip().startswith("#"), anatomy[0]
    heading_hit = next((s for s, t in anatomy if _style_is_heading(s, 2)), None)
    if heading_hit is None:
        families = doc.getStyleFamilies().getByName("ParagraphStyles")
        if families.hasByName("Heading 2"):
            raise AssertionError(f"Anatomy expected Heading 2, got {anatomy!r}")

    assert _graphic_count(doc) >= 1, (
        f"relative HTML <img> was not embedded (graphics={_graphic_count(doc)})"
    )
    urls = _hyperlink_urls(doc)
    assert any("numpy.org" in u for u in urls), (
        f"markdown link was not a Writer hyperlink: body={body!r} urls={urls!r}"
    )


@native_test(nightly=True)
@repo_venv_in_profile()
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_debug_menu_import_and_run_small_numpy_notebook(ctx, doc):
    assert _SMALL_IPYNB.is_file(), f"missing fixture {_SMALL_IPYNB}"

    nb_log = logging.getLogger("writeragent.notebook")
    stream = logging.StreamHandler(sys.stderr)
    stream.setLevel(logging.INFO)
    stream.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    nb_log.addHandler(stream)
    old_level = nb_log.level
    nb_log.setLevel(logging.INFO)

    try:
        _debug_menu_import_and_run(ctx, doc)
    finally:
        nb_log.removeHandler(stream)
        nb_log.setLevel(old_level)


def _debug_menu_import_and_run(ctx, doc) -> None:
    from plugin.notebook.cell_registry import cell_id_to_hex, load_registry
    from plugin.notebook.form_lookup import build_control_index
    from plugin.notebook.notebook_controls import (
        ensure_form_design_mode_off,
        wire_all_notebook_run_buttons,
    )
    from plugin.notebook.form_lookup import read_code_from_field
    from plugin.notebook.notebook_runner import run_cell, run_cell_for_doc_hex
    from plugin.notebook.writer_importer import import_ipynb_to_writer

    boxes = []
    capture = _capture_msgbox(boxes)

    with patch("plugin.notebook.notebook_runner.msgbox", capture):
        stats = import_ipynb_to_writer(doc, str(_SMALL_IPYNB), ctx=ctx)

    assert stats["cells"] == 6
    assert stats["code"] == 3
    assert stats["markdown"] == 3

    body = doc.getText().getString() or ""
    assert body.strip(), "import did not write into the active Writer document"

    paras = _paragraphs(doc)
    para_text = [t for _s, t in paras]
    joined = "\n".join(para_text)
    for title, level in _HEADINGS:
        assert title in joined, f"heading {title!r} missing from body"
        assert f"# {title}" not in joined and f"## {title}" not in joined, (
            f"ATX hashes still visible for {title!r}"
        )
        matching = [(s, t) for s, t in paras if title in t]
        assert matching, f"no paragraph contains {title!r}"
        text = matching[0][1]
        assert not text.lstrip().startswith("#"), f"leading # on {title!r}: {text!r}"
        heading_hit = next((s for s, t in matching if _style_is_heading(s, level)), None)
        assert heading_hit is not None, f"{title!r} expected Heading {level}, got {matching!r}"

    assert "ndarray" in body
    assert "`ndarray`" not in body, "inline backticks remain on ndarray"

    import re as _re

    assert _re.search(r"Cell \d+: Markdown", body) is None, (
        f"Cell N: Markdown chrome still present after import: {body[:800]!r}"
    )
    assert _re.search(r"Cell \d+: Code", body) is None, (
        f"Cell N: Code chrome still present after import: {body[:800]!r}"
    )
    assert not any(t.strip() == "Output" for _s, t in paras), (
        f"visible Output heading after import: {paras!r}"
    )
    assert any(t.strip().startswith("In [") for _s, t in paras), f"In [n]: gutter missing: {paras!r}"

    state = load_registry(doc)
    assert state is not None, "notebook registry missing after Debug-menu import"
    assert len(state.code_cells) == 3
    field_names = [c.code_field_name for c in state.code_cells]
    assert field_names == ["nb_cell_1_code", "nb_cell_3_code", "nb_cell_5_code"]

    draw_names = _draw_control_names(doc)
    for field in field_names:
        assert field in draw_names, f"{field} missing from draw page: {draw_names}"
    for cell in state.code_cells:
        run_name = f"nb_run_{cell_id_to_hex(cell.cell_id)}"
        assert run_name in draw_names, f"{run_name} missing from draw page: {draw_names}"

    models = build_control_index(doc).models_by_name
    for field in field_names:
        assert field in models, f"form lookup missed {field}"

    src1 = read_code_from_field(doc, "nb_cell_1_code")
    src3 = read_code_from_field(doc, "nb_cell_3_code")
    src5 = read_code_from_field(doc, "nb_cell_5_code")
    assert "import numpy" in src1
    assert "np.array" in src3
    assert "a1 * 2" in src5

    ensure_form_design_mode_off(doc)
    wired = wire_all_notebook_run_buttons(ctx, doc)
    assert wired == 1, f"expected one form-level ▶ listener, got {wired}"

    # Shared notebook: kernel — run the three code cells in document order.
    results = []
    for cell in state.code_cells:
        results.append(run_cell(ctx, doc, cell.cell_id))
        out = _output_text_for_cell(doc, cell)
        result = results[-1]
        print(
            f"notebook run cell index={cell.index} field={cell.code_field_name} "
            f"status={result.status} message={result.message!r} output={out!r}",
            flush=True,
        )
        assert out.strip() or result.status == "error", (
            f"cell {cell.index} produced no output under its bookmark "
            f"status={result.status!r} message={result.message!r} "
            f"bookmarks={list(doc.getBookmarks().getElementNames())}"
        )

    state = load_registry(doc)
    assert state is not None
    out1 = _output_text_for_cell(doc, state.code_cells[0])
    out3 = _output_text_for_cell(doc, state.code_cells[1])
    out5 = _output_text_for_cell(doc, state.code_cells[2])
    outputs = (out1, out3, out5)

    # PR 453 treated a sandbox dunder deny as a clean error. That must fail this job.
    for cell, result, out in zip(state.code_cells, results, outputs):
        blob = _run_blob(result, out)
        assert not _is_dunder_version_forbid(blob), (
            f"cell {cell.index} still denied __version__ (must not be the outcome): "
            f"status={result.status!r} message={result.message!r} output={out!r}"
        )
        assert result.status == "ok", (
            f"cell {cell.index} expected ok; "
            f"status={result.status!r} message={result.message!r} output={out!r}"
        )

    assert "NumPy Version" in out1, f"cell 1 stdout missing version: {out1!r}"
    assert "10" in out3 and "20" in out3 and "30" in out3, f"cell 3 array missing: {out3!r}"
    assert "20" in out5 and "40" in out5 and "60" in out5, f"cell 5 multiplied values missing: {out5!r}"
    later = doc.getText().getString() or ""
    ver_at = later.find("NumPy Version")
    arr_at = later.find("1. Creating Arrays")
    assert 0 <= ver_at < arr_at, "cell 1 output was inserted after later markdown (document end dump)"
    mashed = [t for _s, t in _paragraphs(doc) if "NumPy Version" in t and "Cell 3: Markdown" in t]
    assert not mashed, f"stdout concatenated onto next heading: {mashed!r}"
    import re as _re

    assert _re.search(r"Cell \d+: Markdown", later) is None, (
        f"Cell N: Markdown chrome still in document after import/run: {later[:500]!r}"
    )

    draw_after_run = _draw_control_names(doc)
    for field in field_names:
        assert field in draw_after_run, f"{field} vanished from draw page after run: {draw_after_run}"
    for cell in state.code_cells:
        run_name = f"nb_run_{cell_id_to_hex(cell.cell_id)}"
        assert run_name in draw_after_run, f"{run_name} vanished from draw page after run: {draw_after_run}"

    # Re-run cell 1 via the button/protocol path; output must replace, not append.
    cell0 = state.code_cells[0]
    before = _output_text_for_cell(doc, cell0)
    with patch("plugin.notebook.notebook_runner.msgbox", capture):
        run_cell_for_doc_hex(ctx, doc, cell_id_to_hex(cell0.cell_id))
    after = _output_text_for_cell(doc, cell0)
    assert "NumPy Version" in before, f"cell 0 missing NumPy Version before re-run: {before!r}"
    assert after.count("NumPy Version") == 1, f"re-run appended duplicate output: {after!r}"

    # clear_cell_output paragraph-expand: markdown between code cells must survive re-run.
    body_after = doc.getText().getString() or ""
    assert "A Small Introduction to NumPy" in body_after
    assert "1. Creating Arrays" in body_after
    assert "2. Array Operations" in body_after
    draw_after_rerun = _draw_control_names(doc)
    for field in field_names:
        assert field in draw_after_rerun, f"{field} vanished after re-run: {draw_after_rerun}"
    for cell in state.code_cells:
        run_name = f"nb_run_{cell_id_to_hex(cell.cell_id)}"
        assert run_name in draw_after_rerun, f"{run_name} vanished after re-run: {draw_after_rerun}"
    mashed_after = [t for _s, t in _paragraphs(doc) if "NumPy Version" in t and "Cell 3: Markdown" in t]
    assert not mashed_after, f"re-run mashed stdout onto next heading: {mashed_after!r}"
    import re as _re

    assert _re.search(r"Cell \d+: Markdown", body_after) is None, (
        f"Cell N: Markdown chrome present after re-run: {body_after[:500]!r}"
    )

    import plugin.scripting.session_manager as sm

    with patch.object(sm, "_msgbox", lambda *args, **kwargs: None):
        sm.reset_workbook_python_session(ctx, doc)


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_medium_numpy_import_layout_no_run(ctx, doc):
    """Visual fixture: Jupyter-like layout, no Run All, no 184-cell notebook."""
    assert _MEDIUM_IPYNB.is_file(), f"missing fixture {_MEDIUM_IPYNB}"

    import re as _re

    from plugin.notebook.cell_registry import load_registry
    from plugin.notebook.notebook_runner import flush_ui_idle
    from plugin.notebook.writer_importer import import_ipynb_to_writer

    stats = import_ipynb_to_writer(doc, str(_MEDIUM_IPYNB), ctx=ctx)
    flush_ui_idle(ctx)

    assert stats["cells"] == 25
    assert stats["code"] == 11
    assert stats["markdown"] == 14
    assert stats["shapes"] == 22, f"expected 11 ▶ + 11 fields, got shapes={stats['shapes']}"

    body = doc.getText().getString() or ""
    paras = _paragraphs(doc)
    print(
        f"medium import pages={_writer_page_count(doc)} paras={len(paras)} "
        f"shapes={stats['shapes']} in_prompts={sum(1 for _s, t in paras if t.strip().startswith('In ['))} "
        f"numbering={sum(1 for s, _t in paras if 'numbering' in (s or '').lower())}",
        flush=True,
    )
    assert _re.search(r"Cell \d+: Markdown", body) is None, (
        f"Cell N: Markdown chrome after medium import: {body[:800]!r}"
    )
    assert _re.search(r"Cell \d+: Code", body) is None
    assert not any(t.strip() == "Output" for _s, t in paras), f"visible Output heading: {paras!r}"
    assert any(t.strip().startswith("In [") for _s, t in paras), f"In [n]: gutter missing: {paras!r}"
    assert "A Medium Introduction to NumPy" in body
    assert "* **Array**" not in body, f"literal markdown list/bold survived: {body[body.find('Array')-40:body.find('Array')+80]!r}"
    assert "Array" in body

    state = load_registry(doc)
    assert state is not None and len(state.code_cells) == 11
    names = _draw_control_names(doc)
    for cell in state.code_cells:
        assert cell.code_field_name in names, f"{cell.code_field_name} missing: {names}"

    from plugin.notebook.layout import code_field_sizing
    from plugin.notebook.form_lookup import find_control_shape_by_name as _find_control_shape_by_name, read_code_from_field

    # Multi-line In[2] field must be tall enough that the last line is not clipped.
    cell_in2 = state.code_cells[1]
    src_in2 = read_code_from_field(doc, cell_in2.code_field_name)
    lines_in2 = max(1, src_in2.count("\n") + 1)
    shape_in2 = _find_control_shape_by_name(doc, cell_in2.code_field_name)
    assert shape_in2 is not None
    h_in2 = int(shape_in2.getSize().Height)
    want_h = code_field_sizing(src_in2, doc)[0]
    print(f"medium In[2] lines={lines_in2} shape_h={h_in2} want_h={want_h}", flush=True)
    assert lines_in2 >= 10, f"fixture In[2] should be multi-line, got {lines_in2}"
    assert h_in2 >= want_h or h_in2 >= (lines_in2 + 1) * 420, (
        f"In[2] field clips source: height={h_in2} lines={lines_in2} want={want_h}"
    )

    cell_in1 = state.code_cells[0]
    src_in1 = read_code_from_field(doc, cell_in1.code_field_name)
    lines_in1 = max(1, src_in1.count("\n") + 1)
    shape_in1 = _find_control_shape_by_name(doc, cell_in1.code_field_name)
    assert shape_in1 is not None
    h_in1 = int(shape_in1.getSize().Height)
    want_in1 = code_field_sizing(src_in1, doc)[0]
    print(f"medium In[1] lines={lines_in1} shape_h={h_in1} want_h={want_in1}", flush=True)
    assert lines_in1 == 2, f"fixture In[1] should be two source lines, got {lines_in1}"
    # Full extra line of wrap slack. Short cells keep a bit of empty gray.
    assert h_in1 >= want_in1, f"In[1] lost wrap slack: height={h_in1} want={want_in1}"

    from plugin.notebook.cell_registry import cell_id_to_hex
    from plugin.notebook.layout import text_area_width_units

    run_in2 = f"nb_run_{cell_id_to_hex(cell_in2.cell_id)}"
    gutter_in2 = _anchor_paragraph_string(doc, run_in2)
    field_para_in2 = _anchor_paragraph_string(doc, cell_in2.code_field_name)
    field_w = int(shape_in2.getSize().Width)
    area = text_area_width_units(doc)
    print(
        f"medium In[2] gutter={gutter_in2!r} field_para={field_para_in2!r} "
        f"field_w={field_w} area={area}",
        flush=True,
    )
    assert gutter_in2.strip().startswith("In ["), f"▶ not on In [n]: row: {gutter_in2!r}"
    assert not field_para_in2.strip().startswith("In ["), (
        f"field still shares gutter para: {field_para_in2!r}"
    )
    assert field_w >= area - 50, f"field not full text-area width: {field_w} vs {area}"

    cell_in3 = state.code_cells[2]
    src_in3 = read_code_from_field(doc, cell_in3.code_field_name)
    lines_in3 = max(1, src_in3.count("\n") + 1)
    shape_in3 = _find_control_shape_by_name(doc, cell_in3.code_field_name)
    assert shape_in3 is not None
    h_in3 = int(shape_in3.getSize().Height)
    want_in3 = code_field_sizing(src_in3, doc)[0]
    print(f"medium In[3] lines={lines_in3} shape_h={h_in3} want_h={want_in3}", flush=True)
    assert h_in3 >= want_in3 - 5, f"In[3] wrap-clip: height={h_in3} want={want_in3} lines={lines_in3}"
    run_in3 = f"nb_run_{cell_id_to_hex(cell_in3.cell_id)}"
    assert _anchor_paragraph_string(doc, run_in3).strip().startswith("In [")

    why_page = _page_of_text(doc, "Why NumPy?")
    dt_page = _page_of_text(doc, "1. DataTypes and attributes")
    by_page = _paragraphs_with_pages(doc)
    assert why_page is not None and dt_page is not None, (why_page, dt_page)
    assert dt_page == why_page, (
        f"DataTypes heading skipped to page {dt_page} away from Why NumPy on {why_page}"
    )
    pages_used = sorted({pg for pg, _s, _t in by_page})
    for page in pages_used:
        empties = _leading_empty_count(by_page, page)
        assert empties <= 1, (
            f"page {page} starts with {empties} empty paragraphs before content: "
            f"{[t for pg, _s, t in by_page if pg == page][:6]!r}"
        )

    layout = _paragraphs_with_layout(doc)
    box = _page_box(doc)
    assert box is not None, "could not read PageStyles box"
    assert layout, "could not read paragraph layout positions"
    top, _bottom, page_h = box
    for page in pages_used:
        first = next(
            (item for item in layout if item[0] == page and (item[3] or "").strip()),
            None,
        )
        if first is None:
            continue
        _pg, y, _style, text = first
        local_y = _page_local_y(y, page, page_h)
        preview = " ".join((text or "").split())[:48]
        # Skip-before-shape: a quarter-page blank top band is ~5000+ HMM.
        # ViewCursor Y is document-absolute (page 2 was 28441 on a 27940 page).
        if page > 1 and local_y > 0:
            # In [n]: may start a page after a tall unsplittable field (KeepTogether
            # off). That split is preferred over a glued In+field page hole.
            if (text or "").strip().startswith("In ["):
                continue
            # Tall unsplittable fields can push following markdown below the
            # old 2500 HMM band; still fail on a near-empty first half-page.
            assert local_y <= top + 8000, (
                f"page {page} blank top band: {preview!r} at local Y={local_y} "
                f"(raw Y={y}, top margin {top})"
            )


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_medium_run_in2_keeps_in3_controls(ctx, doc):
    """Keith repro: ▶ on medium In[2] must not eat In[3]'s play button and field."""
    assert _MEDIUM_IPYNB.is_file(), f"missing fixture {_MEDIUM_IPYNB}"

    from plugin.notebook.cell_registry import cell_id_to_hex, load_registry
    from plugin.notebook.notebook_controls import (
        ensure_form_design_mode_off,
        wire_all_notebook_run_buttons,
    )
    from plugin.notebook.form_lookup import read_code_from_field
    from plugin.notebook.notebook_runner import flush_ui_idle
    from plugin.notebook.writer_importer import import_ipynb_to_writer

    import_ipynb_to_writer(doc, str(_MEDIUM_IPYNB), ctx=ctx)
    flush_ui_idle(ctx)
    state = load_registry(doc)
    assert state is not None and len(state.code_cells) >= 3
    first_of_pair, second_of_pair = state.code_cells[1], state.code_cells[2]
    src_before = read_code_from_field(doc, second_of_pair.code_field_name)
    assert "a1.shape" in src_before or "shape/ndim" in src_before

    ensure_form_design_mode_off(doc)
    wire_all_notebook_run_buttons(ctx, doc)
    fake = {"status": "ok", "stdout": "a1: [1 2 3]\n", "result": None}
    with (
        patch("plugin.notebook.notebook_runner.msgbox", lambda *_a, **_k: None),
        patch("plugin.notebook.notebook_runner.execute_code", return_value=fake),
    ):
        from plugin.notebook.notebook_runner import run_cell

        result = run_cell(ctx, doc, first_of_pair.cell_id)
    flush_ui_idle(ctx)
    print(
        f"medium run In[2] status={result.status} draw={_draw_control_names(doc)!r}",
        flush=True,
    )
    names = _draw_control_names(doc)
    assert second_of_pair.code_field_name in names, f"In[3] field eaten: {names!r}"
    run_name = f"nb_run_{cell_id_to_hex(second_of_pair.cell_id)}"
    assert run_name in names, f"In[3] ▶ eaten: {names!r}"
    src_after = read_code_from_field(doc, second_of_pair.code_field_name)
    assert src_after.strip() == src_before.strip(), f"In[3] source changed: {src_after!r}"
    assert _anchor_paragraph_string(doc, run_name).strip().startswith("In ["), (
        f"In[3] ▶ left the gutter after run: {_anchor_paragraph_string(doc, run_name)!r}"
    )


def _writer_page_count(doc) -> int | None:
    try:
        vc = doc.getCurrentController().getViewCursor()
        vc.jumpToLastPage()
        return int(vc.getPage())
    except Exception:
        return None


def _page_of_text(doc, needle: str) -> int | None:
    try:
        vc = doc.getCurrentController().getViewCursor()
        enum = doc.getText().createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            try:
                text = str(el.getString() or "")
            except Exception:
                continue
            if needle in text:
                vc.gotoRange(el.getStart(), False)
                return int(vc.getPage())
    except Exception:
        return None
    return None


def _paragraphs_with_pages(doc) -> list[tuple[int, str, str]]:
    out: list[tuple[int, str, str]] = []
    try:
        vc = doc.getCurrentController().getViewCursor()
        enum = doc.getText().createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            try:
                if hasattr(el, "supportsService") and not el.supportsService("com.sun.star.text.Paragraph"):
                    continue
                style = str(el.getPropertyValue("ParaStyleName") or "")
                text = str(el.getString() or "")
                vc.gotoRange(el.getStart(), False)
                page = int(vc.getPage())
            except Exception:
                continue
            out.append((page, style, text))
    except Exception:
        return out
    return out


def _leading_empty_count(by_page: list[tuple[int, str, str]], page: int) -> int:
    n = 0
    seen = False
    for pg, _style, text in by_page:
        if pg != page:
            if seen:
                break
            continue
        seen = True
        if (text or "").strip():
            break
        n += 1
    return n


def _page_local_y(y: int, page: int, page_h: int) -> int:
    """Map ViewCursor.getPosition().Y (document layout) onto one page."""
    if page <= 1 or page_h <= 0:
        return y
    return y - (page - 1) * page_h


def _page_box(doc) -> tuple[int, int, int] | None:
    """(top_margin, bottom_margin, page_height) in 1/100 mm."""
    try:
        families = doc.getStyleFamilies().getByName("PageStyles")
        name = ""
        try:
            name = str(doc.getPropertyValue("PageDescName") or "")
        except Exception:
            name = ""
        style = None
        if name and families.hasByName(name):
            style = families.getByName(name)
        else:
            for candidate in ("Standard", "Default", "Default Page Style"):
                if families.hasByName(candidate):
                    style = families.getByName(candidate)
                    break
        if style is None:
            return None
        return (
            int(style.getPropertyValue("TopMargin")),
            int(style.getPropertyValue("BottomMargin")),
            int(style.getPropertyValue("Height")),
        )
    except Exception:
        return None


def _paragraphs_with_layout(doc) -> list[tuple[int, int, str, str]]:
    """(page, view Y in 1/100 mm, style, text) for skip-before / blank-tail checks."""
    out: list[tuple[int, int, str, str]] = []
    try:
        vc = doc.getCurrentController().getViewCursor()
        enum = doc.getText().createEnumeration()
        while enum_has_more(enum):
            el = enum.nextElement()
            try:
                if hasattr(el, "supportsService") and not el.supportsService("com.sun.star.text.Paragraph"):
                    continue
                style = str(el.getPropertyValue("ParaStyleName") or "")
                text = str(el.getString() or "")
                vc.gotoRange(el.getStart(), False)
                page = int(vc.getPage())
                pos = vc.getPosition()
                y = int(getattr(pos, "Y", 0) or 0)
            except Exception:
                continue
            out.append((page, y, style, text))
    except Exception:
        return out
    return out


_MD_LISTS_QUOTES_IPYNB = (
    Path(__file__).resolve().parents[1] / "fixtures" / "markdown-lists-quotes.ipynb"
)


@native_test
@with_native_doc("writer", hidden=not current_office().options.show_window)
def test_import_nested_lists_blockquotes_and_in_keep_style(ctx, doc):
    """Nested * / ol start=3 / blockquotes; In style must not KeepTogether-glue."""
    from plugin.notebook.layout import STYLE_NOTEBOOK_IN
    from plugin.notebook.notebook_runner import flush_ui_idle
    from plugin.notebook.writer_importer import import_ipynb_to_writer

    assert _MD_LISTS_QUOTES_IPYNB.is_file()
    import_ipynb_to_writer(doc, str(_MD_LISTS_QUOTES_IPYNB), ctx=ctx)
    flush_ui_idle(ctx)
    body = doc.getText().getString() or ""
    assert "Ask for help" in body
    assert "NumPy documentation" in body
    assert "Note:" in body or "Important to remember" in body
    assert "how to find unique elements" in body
    assert "After the list" in body
    # Literal markdown markers must not survive as body text.
    assert "* [NumPy" not in body
    assert "> **Note" not in body
    assert '> "how to find' not in body
    paras = _paragraphs(doc)
    numbered = [t.strip() for _s, t in paras if "Ask for help" in t]
    assert numbered, f"Ask for help missing: {paras!r}"
    # Writer may show "3." or keep list numbering in Numbering; do not accept a
    # restarted "1. **Ask for help**" from a fresh <ol>.
    assert not any(t.lstrip().startswith("1.") and "Ask for help" in t for t in numbered)
    numbered_paras = _paragraphs_with_numbering(doc)
    help_heading = [
        (style, numbering, text, level)
        for style, numbering, text, level in numbered_paras
        if "Where can I get help?" in text
    ]
    assert help_heading, f"help heading missing: {numbered_paras!r}"
    assert not _is_leftover_list_numbering(help_heading[0][1]), (
        f"help heading inherited leftover numbering: {help_heading!r}"
    )
    ask = [
        (style, numbering, text, level)
        for style, numbering, text, level in numbered_paras
        if "Ask for help" in text
    ]
    assert ask, f"Ask for help missing from numbered paras: {numbered_paras!r}"
    assert ask[0][1], f"Ask for help lost list numbering: {ask!r}"
    assert ask[0][3] == 0, (
        f"Ask for help is leftover nested-ul (level {ask[0][3]}), not outer ol: {ask!r}"
    )
    assert not any(t.lstrip().startswith("1.") for _s, _n, t, _lvl in ask), (
        f"Ask for help restarted as literal 1.: {ask!r}"
    )
    after_list = [
        (style, numbering, text, level)
        for style, numbering, text, level in numbered_paras
        if "After the list" in text
    ]
    assert after_list, f"After the list heading missing: {numbered_paras!r}"
    assert not _is_leftover_list_numbering(after_list[0][1]), (
        f"list-then-h2 leaked numbering onto After the list: {after_list!r}"
    )
    unique_quote = [
        (style, numbering, text, level)
        for style, numbering, text, level in numbered_paras
        if "unique elements" in text
    ]
    assert unique_quote, f"unique-elements quote missing: {numbered_paras!r}"
    unique_style = (unique_quote[0][0] or "").lower()
    assert "block" in unique_style or "quot" in unique_style, (
        f"unique-elements quote style is not block quotation: {unique_quote!r}"
    )
    assert unique_quote[0][1] == "", (
        f"unique-elements quote inherited leftover numbering: {unique_quote!r}"
    )
    note_quote = [
        (style, numbering, text, level)
        for style, numbering, text, level in numbered_paras
        if "ndarray" in text or "Note:" in text
    ]
    assert note_quote, f"Note/ndarray blockquote missing: {numbered_paras!r}"
    assert all(numbering == "" for _s, numbering, _t, _lvl in note_quote), (
        f"Note/ndarray blockquote inherited leftover numbering: {note_quote!r}"
    )
    families = doc.getStyleFamilies()
    para_styles = families.getByName("ParagraphStyles")
    assert para_styles.hasByName(STYLE_NOTEBOOK_IN)
    in_style = para_styles.getByName(STYLE_NOTEBOOK_IN)
    info = in_style.getPropertySetInfo()
    assert info.hasPropertyByName("ParaKeepTogether")
    assert in_style.getPropertyValue("ParaKeepTogether") is False


@native_test
@with_native_doc("writer")
def test_doc_body_nonempty_sees_in_flow_image_uno(ctx, doc):
    from plugin.notebook.layout import OUTPUT_IMAGE_TITLE
    from plugin.notebook.writer_importer import (
        _append_body_paragraph,
        _doc_body_nonempty,
        _insert_image_in_flow,
    )

    assert not _doc_body_nonempty(doc)
    raw = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    )
    ok = _insert_image_in_flow(doc, raw=raw, mime="image/png", images_before=0, title=OUTPUT_IMAGE_TITLE, ctx=ctx)
    assert ok, "in-flow image insertion failed"
    assert _doc_body_nonempty(doc)
    _append_body_paragraph(doc, "after image", "Text Body", lead_break=True)
    paras = _paragraphs(doc)
    assert len(paras) >= 2, f"expected at least 2 paragraphs, got {len(paras)}: {paras!r}"
    after_paras = [p for p in paras if "after image" in p[1]]
    assert after_paras, f"'after image' paragraph missing: {paras!r}"
    graphic_paras = [p for p in paras if p is not after_paras[0]]
    assert all("after image" not in p[1] for p in graphic_paras)


@native_test
@with_native_doc("writer")
def test_import_large_code_cell_stores_full_source_uno(ctx, doc):
    import json
    import tempfile
    from plugin.notebook.cell_registry import load_registry
    from plugin.notebook.layout import _MAX_IMPORT_TEXT_CHARS
    from plugin.notebook.form_lookup import read_code_from_field
    from plugin.notebook.writer_importer import import_ipynb_to_writer

    sentinel_last_line = "# UNIQUE_END_SENTINEL_12345"
    lines = [f"line_{i} = {i}\n" for i in range((_MAX_IMPORT_TEXT_CHARS + 1000) // 12)]
    lines.append(sentinel_last_line + "\n")
    source_code = "".join(lines)
    assert len(source_code) > _MAX_IMPORT_TEXT_CHARS

    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": source_code,
            },
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    ipynb_path = Path(handle.name)
    try:
        import_ipynb_to_writer(doc, str(ipynb_path), ctx=ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        actual_code = read_code_from_field(doc, cell.code_field_name)
        assert actual_code == source_code
        assert sentinel_last_line in (actual_code or "")
    finally:
        try:
            ipynb_path.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer")
def test_import_failed_output_image_placeholder_cleared_on_rerun_uno(ctx, doc):
    """Imported failed-image placeholder is output-styled so clear_cell_output clears it and trailing stdout."""
    import json
    import tempfile

    from plugin.notebook.cell_registry import load_registry
    from plugin.notebook.layout import IMAGE_OMITTED_TEXT
    from plugin.notebook.notebook_runner import clear_cell_output
    from plugin.notebook.writer_importer import import_ipynb_to_writer

    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    payload = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": 1,
                "outputs": [
                    {"output_type": "display_data", "data": {"image/png": png_b64}, "metadata": {}},
                    {"output_type": "stream", "name": "stdout", "text": "OLD_STDOUT\n"},
                ],
                "source": "plot()\n",
            },
            {"cell_type": "markdown", "metadata": {}, "source": "## After\n"},
        ],
    }
    handle = tempfile.NamedTemporaryFile(suffix=".ipynb", delete=False, mode="w", encoding="utf-8")
    with handle as fh:
        json.dump(payload, fh)
    ipynb_path = Path(handle.name)
    try:
        with patch("plugin.notebook.writer_importer._insert_image_in_flow", return_value=False):
            import_ipynb_to_writer(doc, str(ipynb_path), ctx=ctx)
        state = load_registry(doc)
        assert state is not None and len(state.code_cells) == 1
        cell = state.code_cells[0]
        body_before = doc.getText().getString() or ""
        assert IMAGE_OMITTED_TEXT in body_before
        assert "OLD_STDOUT" in body_before

        clear_cell_output(doc, cell)
        body_after = doc.getText().getString() or ""
        assert IMAGE_OMITTED_TEXT not in body_after, f"placeholder survived clear: {_paragraphs(doc)!r}"
        assert "OLD_STDOUT" not in body_after, f"trailing stdout survived clear: {_paragraphs(doc)!r}"
        assert body_after.count("After") == 1, f"following heading corrupted: {_paragraphs(doc)!r}"
    finally:
        try:
            ipynb_path.unlink()
        except OSError:
            pass


@native_test
@with_native_doc("writer")
def test_trim_trailing_empty_paragraph_keeps_in_flow_graphic_uno(ctx, doc):
    from plugin.notebook.layout import OUTPUT_IMAGE_TITLE
    from plugin.notebook.writer_importer import (
        _append_body_paragraph,
        _append_paragraph_break_at_end,
        _insert_image_in_flow,
        _trim_trailing_empty_paragraph,
    )

    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
        b"\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
        b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
        b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    _append_body_paragraph(doc, "First paragraph", "Text Body", lead_break=False)
    _append_paragraph_break_at_end(doc)
    assert _insert_image_in_flow(doc, raw=png_1x1, mime="image/png", images_before=0, title=OUTPUT_IMAGE_TITLE, ctx=ctx)
    assert _graphic_count(doc) == 1

    # Trailing paragraph holds only the AS_CHARACTER graphic: trim must preserve it.
    _trim_trailing_empty_paragraph(doc)
    assert _graphic_count(doc) == 1, "trailing AS_CHARACTER graphic was deleted by trim"

    # A truly empty trailing paragraph after the graphic is still trimmed.
    _append_paragraph_break_at_end(doc)
    paras_before = _paragraphs(doc)
    _trim_trailing_empty_paragraph(doc)
    paras_after = _paragraphs(doc)
    assert len(paras_after) == len(paras_before) - 1, (
        f"truly empty trailing paragraph was not trimmed: before={paras_before!r} after={paras_after!r}"
    )
    assert _graphic_count(doc) == 1


@native_test
@with_native_doc("writer")
def test_markdown_html_fallback_no_extra_blank_paragraph_uno(ctx, doc):
    from plugin.notebook.writer_importer import (
        _RemoteImageBudget,
        _append_body_paragraph,
        _append_markdown_cell,
    )

    _append_body_paragraph(doc, "Intro", "Text Body", lead_break=False)

    def fail_html(*_args, **_kwargs):
        raise RuntimeError("simulated HTML filter failure")

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor", fail_html):
        _append_markdown_cell(doc, "- alpha\n- beta", lead_break=True, budget=_RemoteImageBudget())
        _append_markdown_cell(doc, "> quoted line", lead_break=True, budget=_RemoteImageBudget())

    texts = [t for _s, t in _paragraphs(doc)]
    assert texts == ["Intro", "• alpha", "• beta", "quoted line"], f"unexpected blank paragraphs: {texts!r}"


@native_test
@with_native_doc("writer")
def test_markdown_image_after_list_clears_numbering_uno(ctx, doc):
    import base64
    import tempfile
    from plugin.notebook.writer_importer import _RemoteImageBudget, _append_markdown_cell

    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    with tempfile.TemporaryDirectory() as tmpdir:
        (Path(tmpdir) / "plot.png").write_bytes(base64.b64decode(png_b64))
        _append_markdown_cell(
            doc,
            "- A\n- B\n\n![x](plot.png)",
            lead_break=False,
            budget=_RemoteImageBudget(),
            notebook_dir=tmpdir,
            ctx=ctx,
        )

    rows = _paragraphs_with_numbering(doc)
    assert len(rows) >= 3, f"expected list rows plus image paragraph: {rows!r}"
    assert rows[0][2] == "A" and rows[0][1], f"expected numbering on first list item: {rows!r}"
    assert rows[1][2] == "B" and rows[1][1], f"expected numbering on second list item: {rows!r}"
    assert rows[-1][1] == "", f"markdown image inherited list numbering: {rows!r}"
