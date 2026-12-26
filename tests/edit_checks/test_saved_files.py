# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for :mod:`tests.edit_checks.saved_files` without LibreOffice."""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import openpyxl

from tests.edit_checks import saved_files
from tests.edit_checks.saved_files import check_saved_file, new_file_problems

_CONTENT_TYPES_DOCX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml"
    ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/theme/theme1.xml"
    ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>
</Types>"""

_ROOT_RELS_DOCX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    Target="word/document.xml"/>
</Relationships>"""

_DOC_RELS_DOCX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme"
    Target="theme/theme1.xml"/>
  <Relationship Id="rIdExt"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
    Target="https://example.com/portal"
    TargetMode="External"/>
</Relationships>"""

_THEME_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office">
  <a:themeElements>
    <a:clrScheme name="TestScheme">
      <a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>
      <a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>
      <a:dk2><a:srgbClr val="44546A"/></a:dk2>
      <a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>
      <a:accent1><a:srgbClr val="4472C4"/></a:accent1>
      <a:accent2><a:srgbClr val="ED7D31"/></a:accent2>
      <a:accent3><a:srgbClr val="A5A5A5"/></a:accent3>
      <a:accent4><a:srgbClr val="FFC000"/></a:accent4>
      <a:accent5><a:srgbClr val="5B9BD5"/></a:accent5>
      <a:accent6><a:srgbClr val="70AD47"/></a:accent6>
      <a:hlink><a:srgbClr val="0563C1"/></a:hlink>
      <a:folHlink><a:srgbClr val="954F72"/></a:folHlink>
    </a:clrScheme>
  </a:themeElements>
</a:theme>"""


def _wrap_body(body_xml: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )


def _write_docx(
    tmp_path: Path,
    name: str,
    body_xml: str,
    *,
    doc_rels: str = _DOC_RELS_DOCX,
    extra_parts: dict[str, str] | None = None,
) -> Path:
    out = tmp_path / name
    parts: dict[str, str] = {
        "[Content_Types].xml": _CONTENT_TYPES_DOCX,
        "_rels/.rels": _ROOT_RELS_DOCX,
        "word/_rels/document.xml.rels": doc_rels,
        "word/document.xml": _wrap_body(body_xml),
        "word/theme/theme1.xml": _THEME_XML,
    }
    if extra_parts:
        parts.update(extra_parts)
    with zipfile.ZipFile(out, "w") as zf:
        for part_name, content in parts.items():
            zf.writestr(part_name, content.encode("utf-8"))
    return out


def test_clean_docx_and_tint_shade_that_agree(tmp_path: Path) -> None:
    # accent1 = #4472C4; themeTint="99" (153/255 = 0.60) -> #8FAADB; themeShade="BF" (191/255 = 0.75) -> #2F5597.
    body = (
        '<w:p><w:r><w:rPr>'
        '<w:color w:themeColor="accent1" w:val="4472C4"/>'
        '<w:u w:val="single" w:themeColor="accent1" w:themeTint="99" w:color="8FAADB"/>'
        '<w:shd w:val="clear" w:themeFill="accent1" w:themeFillShade="BF" w:fill="2F5597"/>'
        '</w:rPr><w:t>Matching theme colors</w:t></w:r></w:p>'
        '<w:p><w:hyperlink r:id="rIdExt"><w:r><w:t>Portal</w:t></w:r></w:hyperlink></w:p>'
    )
    path = _write_docx(tmp_path, "clean.docx", body)
    assert check_saved_file(path) == []


def test_color_that_disagrees_reported(tmp_path: Path) -> None:
    body = (
        '<w:p><w:r><w:rPr>'
        '<w:color w:themeColor="accent1" w:val="CC3300"/>'
        '<w:u w:val="single" w:themeColor="accent2" w:color="00FF00"/>'
        '<w:shd w:val="clear" w:themeFill="accent1" w:themeFillTint="99" w:fill="112233"/>'
        '</w:rPr><w:t>Mismatched</w:t></w:r></w:p>'
    )
    path = _write_docx(tmp_path, "bad_color.docx", body)
    problems = check_saved_file(path)
    assert len(problems) == 3, problems
    assert any("w:color" in p and "accent1" in p and "#CC3300" in p for p in problems)
    assert any("w:u" in p and "accent2" in p and "#00FF00" in p for p in problems)
    assert any("w:shd" in p and "accent1" in p and "#112233" in p for p in problems)


def test_missing_target_and_missing_relationship_id(tmp_path: Path) -> None:
    bad_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme"
    Target="theme/theme1.xml"/>
  <Relationship Id="rIdGhost"
    Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
    Target="media/missing.png"/>
</Relationships>"""
    body = '<w:p><w:hyperlink r:id="rIdMissing"><w:r><w:t>Broken</w:t></w:r></w:hyperlink></w:p>'
    path = _write_docx(tmp_path, "bad_rels.docx", body, doc_rels=bad_rels)
    problems = check_saved_file(path)
    assert any("missing target" in p and "media/missing.png" in p for p in problems), problems
    assert any("missing relationship" in p and "rIdMissing" in p for p in problems), problems


def test_doubled_ids_within_each_kind(tmp_path: Path) -> None:
    # Same w:id across different kinds (bookmarkStart, comment, footnote) is allowed;
    # doubling within a kind must be flagged.
    body = (
        '<w:p>'
        '<w:bookmarkStart w:id="1" w:name="First"/>'
        '<w:bookmarkEnd w:id="1"/>'
        '<w:bookmarkStart w:id="1" w:name="Second"/>'
        '<w:bookmarkEnd w:id="1"/>'
        '<w:r><w:t>Body</w:t></w:r>'
        '</w:p>'
    )
    comments = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:comment w:id="1"><w:p><w:r><w:t>One</w:t></w:r></w:p></w:comment>'
        '<w:comment w:id="1"><w:p><w:r><w:t>Two</w:t></w:r></w:p></w:comment>'
        '</w:comments>'
    )
    footnotes = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:footnote w:id="1"><w:p><w:r><w:t>Note A</w:t></w:r></w:p></w:footnote>'
        '<w:footnote w:id="1"><w:p><w:r><w:t>Note B</w:t></w:r></w:p></w:footnote>'
        '</w:footnotes>'
    )
    path = _write_docx(
        tmp_path,
        "dup_ids.docx",
        body,
        extra_parts={"word/comments.xml": comments, "word/footnotes.xml": footnotes},
    )
    problems = check_saved_file(path)
    assert len(problems) == 3, problems
    assert any("duplicate bookmarkStart" in p and "'1'" in p for p in problems)
    assert any("duplicate comment" in p and "'1'" in p for p in problems)
    assert any("duplicate footnote" in p and "'1'" in p for p in problems)


def test_unparseable_xml_and_pptx_missing_target(tmp_path: Path) -> None:
    broken_docx = _write_docx(
        tmp_path,
        "broken_xml.docx",
        "<w:p><w:r><w:t>ok</w:t></w:r></w:p>",
        extra_parts={"word/settings.xml": "<w:settings><w:unclosed></w:settings>"},
    )
    problems = check_saved_file(broken_docx)
    assert any("unparseable XML" in p and "word/settings.xml" in p for p in problems), problems

    pptx = tmp_path / "broken.pptx"
    with zipfile.ZipFile(pptx, "w") as zf:
        zf.writestr(
            "ppt/slides/_rels/slide1.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://example.com/layout" Target="../slideLayouts/missing.xml"/>'
            "</Relationships>",
        )
        zf.writestr("ppt/slides/slide1.xml", '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>')
    pptx_problems = check_saved_file(pptx)
    assert any("missing target" in p and "../slideLayouts/missing.xml" in p for p in pptx_problems), pptx_problems


def test_xlsx_openpyxl_check_and_new_file_problems(tmp_path: Path) -> None:
    ok_xlsx = tmp_path / "ok.xlsx"
    wb = openpyxl.Workbook()
    wb.active["A1"] = "Hello"
    wb.save(ok_xlsx)
    wb.close()
    assert check_saved_file(ok_xlsx) == []

    bad_xlsx = tmp_path / "bad.xlsx"
    with zipfile.ZipFile(bad_xlsx, "w") as zf:
        zf.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
    bad_problems = check_saved_file(bad_xlsx)
    assert any("openpyxl failed" in p for p in bad_problems), bad_problems

    assert new_file_problems(["old", "dup"], ["old", "dup", "dup", "new"]) == ["dup", "new"]


def test_new_file_problems_ignores_temporary_saved_file_names(tmp_path: Path) -> None:
    """The same broken package under two names is not reported as a new problem."""
    payload = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
    for ext in (".xlsx", ".docx"):
        first = tmp_path / f"first{ext}"
        second = tmp_path / f"second{ext}"
        for path in (first, second):
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("[Content_Types].xml", payload)
        first_problems = check_saved_file(first)
        second_problems = check_saved_file(second)
        assert first_problems and second_problems
        assert new_file_problems(first_problems, second_problems) == []

    macro_types = _CONTENT_TYPES_DOCX.replace(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
        "application/vnd.ms-word.document.macroEnabled.main+xml",
    )
    first_macro = _write_docx(
        tmp_path, "first_macro.docx", "<w:p/>", extra_parts={"[Content_Types].xml": macro_types}
    )
    second_macro = _write_docx(
        tmp_path, "second_macro.docx", "<w:p/>", extra_parts={"[Content_Types].xml": macro_types}
    )
    first_macro_problems = check_saved_file(first_macro)
    second_macro_problems = check_saved_file(second_macro)
    assert first_macro_problems and second_macro_problems
    assert all(
        str(first_macro) not in p and str(second_macro) not in p
        for p in first_macro_problems + second_macro_problems
    )
    assert new_file_problems(first_macro_problems, second_macro_problems) == []


def test_clr_scheme_mapping_remap_agrees_and_disagrees(tmp_path: Path) -> None:
    # Remap bg1 -> dark1 (#000000) and t1 -> light1 (#FFFFFF) via word/settings.xml.
    settings_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:settings xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:clrSchemeMapping w:bg1="dark1" w:t1="light1" w:bg2="dark2" w:t2="light2"'
        ' w:accent1="accent1" w:accent2="accent2" w:accent3="accent3" w:accent4="accent4"'
        ' w:accent5="accent5" w:accent6="accent6" w:hyperlink="hyperlink"'
        ' w:followedHyperlink="followedHyperlink"/>'
        "</w:settings>"
    )
    agrees = _write_docx(
        tmp_path,
        "remap_agrees.docx",
        '<w:p><w:r><w:rPr><w:color w:themeColor="text1" w:val="FFFFFF"/></w:rPr><w:t>Light</w:t></w:r></w:p>',
        extra_parts={"word/settings.xml": settings_xml},
    )
    assert check_saved_file(agrees) == []

    disagrees = _write_docx(
        tmp_path,
        "remap_disagrees.docx",
        '<w:p><w:r><w:rPr><w:color w:themeColor="text1" w:val="000000"/></w:rPr><w:t>Wrong</w:t></w:r></w:p>',
        extra_parts={"word/settings.xml": settings_xml},
    )
    assert check_saved_file(disagrees) == [
        "theme color disagrees in word/document.xml: w:color themeColor='text1' expects #FFFFFF, got #000000"
    ]


def test_theme_color_none_and_missing_theme_part_are_skipped(tmp_path: Path) -> None:
    none_path = _write_docx(
        tmp_path,
        "none.docx",
        '<w:p><w:r><w:rPr><w:color w:themeColor="none" w:val="CC3300"/></w:rPr><w:t>None</w:t></w:r></w:p>',
    )
    assert check_saved_file(none_path) == []

    no_theme = tmp_path / "notheme.docx"
    clean_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>"""
    with zipfile.ZipFile(no_theme, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_DOCX)
        zf.writestr("_rels/.rels", _ROOT_RELS_DOCX)
        zf.writestr("word/_rels/document.xml.rels", clean_rels)
        zf.writestr(
            "word/document.xml",
            _wrap_body(
                '<w:p><w:r><w:rPr><w:color w:themeColor="accent1" w:val="4472C4"/></w:rPr><w:t>A</w:t></w:r></w:p>'
            ),
        )
    assert check_saved_file(no_theme) == []


def test_stdlib_checks_still_run_without_optional_docx_and_openpyxl(tmp_path: Path) -> None:
    bad = _write_docx(
        tmp_path,
        "mismatch_no_libs.docx",
        '<w:p><w:r><w:rPr><w:color w:themeColor="accent1" w:val="CC3300"/></w:rPr><w:t>X</w:t></w:r></w:p>',
    )
    with patch.object(saved_files, "_docx", None), patch.object(saved_files, "_openpyxl", None):
        problems = check_saved_file(bad)
    assert len(problems) == 1 and "accent1" in problems[0] and "#CC3300" in problems[0], problems


def test_library_check_runs_in_the_named_python_when_this_one_lacks_it(tmp_path: Path) -> None:
    bad = tmp_path / "bad.xlsx"
    with zipfile.ZipFile(bad, "w") as zf:
        zf.writestr("readme.txt", "not a workbook")
    with (
        patch.object(saved_files, "_openpyxl", None),
        patch.dict("os.environ", {saved_files.LIBRARY_PYTHON_ENV: sys.executable}),
    ):
        problems = check_saved_file(bad)
    assert len(problems) == 1 and problems[0].startswith("openpyxl failed to open the file"), problems
    assert str(bad) not in problems[0]


def test_library_check_child_does_not_hand_off_again(tmp_path: Path) -> None:
    """A named interpreter that lacks the library too must not start a further child."""
    saved = tmp_path / "saved.xlsx"
    with zipfile.ZipFile(saved, "w") as zf:
        zf.writestr("readme.txt", "x")
    with (
        patch.object(saved_files, "_openpyxl", None),
        patch.dict("os.environ", {saved_files.LIBRARY_PYTHON_ENV: sys.executable}),
        patch.object(saved_files.subprocess, "run") as run,
    ):
        run.return_value.stdout = "[]"
        assert check_saved_file(saved) == []
    assert run.call_count == 1
    assert saved_files.LIBRARY_PYTHON_ENV not in run.call_args.kwargs["env"]
