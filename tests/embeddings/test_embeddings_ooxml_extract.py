# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.embeddings.venv.embeddings_ooxml_extract."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from plugin.embeddings.venv import embeddings_ooxml_extract as ooxml


def test_extract_csv_rows(tmp_path: Path):
    path = tmp_path / "data.csv"
    path.write_text("a,b\n1,2\n\n", encoding="utf-8")
    assert ooxml.extract_csv_rows(str(path)) == ["a\tb", "1\t2"]


@pytest.mark.parametrize(
    "value, value_2, value_3, value_4",
    [
        pytest.param("notes.txt", "First block\n\nSecond block\n", "First block", "Second block", id="blank-lines"),
        pytest.param("lines.txt", "alpha\nbeta\n", "alpha", "beta", id="single-newlines"),
    ],
)
def test_extract_plaintext_paragraphs_blank_lines(tmp_path: Path, value, value_2, value_3, value_4):
    path = tmp_path / value
    path.write_text(value_2, encoding="utf-8")
    assert ooxml.extract_plaintext_paragraphs(str(path)) == [value_3, value_4]

@pytest.mark.parametrize(
    "rtf, expected",
    [
        pytest.param(r"{\rtf1 hello \par world}", ["hello", "world"], id="paragraphs"),
        pytest.param(r"{\rtf1 \pard\plain Fee\par}", ["Fee"], id="pard-is-not-par"),
        pytest.param(r"{\rtf1 Fee is {\deleted\revauthdel1 five {\b bold} }{\revised\revauth1 nine} percent.}", ["Fee is nine percent."], id="deleted-group"),
        pytest.param(r"{\rtf1 {\deleted gone\deleted0 kept}}", ["kept"], id="deletion-turned-off"),
        pytest.param(r"{\rtf1 \deleted gone\par\pard\plain Next.}", ["Next."], id="plain-resets-deletion"),
        pytest.param(r"{\rtf1 {\deleted a \} b}Kept.}", ["Kept."], id="escaped-brace-in-deletion"),
    ],
)
def test_extract_rtf_paragraphs(tmp_path: Path, rtf: str, expected: list[str]):
    path = tmp_path / "doc.rtf"
    path.write_text(rtf, encoding="utf-8")
    assert ooxml.extract_rtf_paragraphs(str(path)) == expected


@pytest.mark.parametrize(
    "value, value_2, value_3",
    [
        pytest.param(b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
 xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide text</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld>
</p:sld>""", "deck.pptx", "[Slide: Slide1]\tSlide text", id="single-run"),
        pytest.param(b"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
 xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld><p:spTree><p:sp><p:txBody>
    <a:p><a:r><a:t>First </a:t></a:r><a:r><a:t>run</a:t></a:r></a:p>
    <a:p><a:r><a:t>Second paragraph</a:t></a:r></a:p>
  </p:txBody></p:sp></p:spTree></p:cSld>
</p:sld>""", "deck3.pptx", "[Slide: Slide1]\tFirst run\nSecond paragraph", id="paragraphs-and-runs"),
    ],
)
def test_extract_pptx_passages(tmp_path: Path, value, value_2, value_3):
    slide_xml = value
    pptx = tmp_path / value_2
    with zipfile.ZipFile(pptx, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", slide_xml)
    passages = ooxml.extract_pptx_passages(str(pptx))
    assert passages == [value_3]


def test_extract_pptx_passages_order_and_notes(tmp_path: Path):
    pptx = tmp_path / "deck2.pptx"
    with zipfile.ZipFile(pptx, "w") as zf:
        zf.writestr("ppt/presentation.xml", '''<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<p:sldIdLst>
<p:sldId id="256" r:id="rId2"/>
<p:sldId id="257" r:id="rId3"/>
</p:sldIdLst>
</p:presentation>''')

        zf.writestr("ppt/_rels/presentation.xml.rels", '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide10.xml"/>
<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>
</Relationships>''')

        zf.writestr("ppt/slides/slide10.xml", '''<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide 1 text</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>''')

        zf.writestr("ppt/slides/slide2.xml", '''<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide 2 text</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>''')

        zf.writestr("ppt/slides/_rels/slide10.xml.rels", '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide1.xml"/>
</Relationships>''')
        zf.writestr("ppt/slides/_rels/slide2.xml.rels", '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide2.xml"/>
</Relationships>''')

        zf.writestr("ppt/notesSlides/notesSlide1.xml", '''<p:notes xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide 1 notes</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>''')

        zf.writestr("ppt/notesSlides/notesSlide2.xml", '''<p:notes xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide 2 notes</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>''')

    passages = ooxml.extract_pptx_passages(str(pptx))
    assert passages == [
        "[Slide: Slide1]\tSlide 1 text",
        "[Notes: Slide1]\tSlide 1 notes",
        "[Slide: Slide2]\tSlide 2 text",
        "[Notes: Slide2]\tSlide 2 notes"
    ]


def test_extract_pptx_passages_normalizes_relative_slide_targets(tmp_path: Path):
    pptx = tmp_path / "rel_targets.pptx"
    with zipfile.ZipFile(pptx, "w") as zf:
        zf.writestr("ppt/presentation.xml", '''<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<p:sldIdLst>
<p:sldId id="256" r:id="rId1"/>
<p:sldId id="257" r:id="rId2"/>
<p:sldId id="258" r:id="rId3"/>
</p:sldIdLst>
</p:presentation>''')
        zf.writestr("ppt/_rels/presentation.xml.rels", '''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="./slides/slide2.xml"/>
<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="../ppt/slides/slide3.xml"/>
</Relationships>''')
        for idx in (1, 2, 3):
            zf.writestr(
                f"ppt/slides/slide{idx}.xml",
                f'<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                f'<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Slide{idx}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>',
            )
    assert ooxml.extract_pptx_passages(str(pptx)) == [
        "[Slide: Slide1]\tSlide1",
        "[Slide: Slide2]\tSlide2",
        "[Slide: Slide3]\tSlide3",
    ]


def test_extract_docx_paragraphs_uses_python_docx(tmp_path: Path):
    pytest.importorskip("docx")
    from docx import Document

    path = tmp_path / "file.docx"
    document = Document()
    document.add_paragraph("Hello")
    document.add_paragraph("")
    document.add_paragraph("World")
    document.save(path)
    assert ooxml.extract_docx_paragraphs(str(path)) == ["Hello", "World"]


def test_extract_spreadsheet_rows_xlsx(tmp_path: Path):
    pytest.importorskip("openpyxl")
    from openpyxl import Workbook

    path = tmp_path / "book.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws["A1"] = "Revenue"
    ws["B1"] = 100
    wb.save(path)
    rows = ooxml.extract_spreadsheet_rows(str(path))
    assert rows == ["[Sheet: Budget]\tRevenue\t100"]
