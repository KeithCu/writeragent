# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.embeddings.embeddings_locale."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from plugin.embeddings import embeddings_locale as loc_mod

ODF_STYLES_DE = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0">
  <office:styles>
    <style:default-style style:family="paragraph">
      <style:text-properties fo:language="de" fo:country="DE"/>
    </style:default-style>
  </office:styles>
</office:document-styles>"""

ODF_META_FR = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-meta xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
  <office:meta><dc:language>fr-FR</dc:language></office:meta>
</office:document-meta>"""

DOCX_CORE_EN = b"""<?xml version="1.0" encoding="UTF-8"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
  <dc:language>en-GB</dc:language>
</cp:coreProperties>"""


def _write_odt(path: Path, *, styles: bytes | None = None, meta: bytes | None = None) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        if styles is not None:
            zf.writestr("styles.xml", styles)
        if meta is not None:
            zf.writestr("meta.xml", meta)


def test_odf_locale_from_styles_xml(tmp_path: Path) -> None:
    odt = tmp_path / "german.odt"
    _write_odt(odt, styles=ODF_STYLES_DE)
    assert loc_mod.resolve_document_locale_bcp47(str(odt)) == "de-DE"


def test_odf_locale_meta_fallback_when_styles_missing(tmp_path: Path) -> None:
    odt = tmp_path / "french.odt"
    _write_odt(odt, meta=ODF_META_FR)
    assert loc_mod.resolve_document_locale_bcp47(str(odt)) == "fr-FR"


def test_odf_styles_preferred_over_meta(tmp_path: Path) -> None:
    odt = tmp_path / "mixed.odt"
    _write_odt(odt, styles=ODF_STYLES_DE, meta=ODF_META_FR)
    assert loc_mod.resolve_document_locale_bcp47(str(odt)) == "de-DE"


def test_docx_locale_from_core_xml(tmp_path: Path) -> None:
    docx = tmp_path / "english.docx"
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr("docProps/core.xml", DOCX_CORE_EN)
    assert loc_mod.resolve_document_locale_bcp47(str(docx)) == "en-GB"


def test_resolve_skips_non_prose_extension(tmp_path: Path) -> None:
    ods = tmp_path / "sheet.ods"
    ods.write_bytes(b"not odf")
    assert loc_mod.resolve_document_locale_bcp47(str(ods)) is None


def test_langdetect_from_body_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loc_mod, "_langdetect_from_sample", lambda _sample: "de-DE")
    assert loc_mod.resolve_document_locale_bcp47("/tmp/notes.txt", body_sample="Guten Tag.") == "de-DE"


def test_langdetect_on_txt_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("Das ist ein Test.", encoding="utf-8")
    monkeypatch.setattr(loc_mod, "_langdetect_from_sample", lambda _sample: "de-DE")
    assert loc_mod.resolve_document_locale_bcp47(str(path)) == "de-DE"


ODF_CONTENT_MIXED = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0">
  <office:automatic-styles>
    <style:style style:name="German" style:family="text">
      <style:text-properties fo:language="de" fo:country="DE"/>
    </style:style>
  </office:automatic-styles>
  <office:body><office:text>
    <text:p>Hello. <text:span text:style-name="German">Guten Tag.</text:span></text:p>
  </office:text></office:body>
</office:document-content>"""

ODF_STYLES_EN = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0">
  <office:styles>
    <style:default-style style:family="paragraph">
      <style:text-properties fo:language="en" fo:country="US"/>
    </style:default-style>
  </office:styles>
</office:document-styles>"""

DOCX_DOCUMENT_MIXED = b"""<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p>
      <w:r><w:rPr><w:lang w:val="en-US"/></w:rPr><w:t>Hello. </w:t></w:r>
      <w:r><w:rPr><w:lang w:val="de-DE"/></w:rPr><w:t>Guten Tag.</w:t></w:r>
    </w:p>
  </w:body>
</w:document>"""


def _write_odt_with_content(path: Path, *, content: bytes, styles: bytes | None = None) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("content.xml", content)
        if styles is not None:
            zf.writestr("styles.xml", styles)


def test_load_odf_style_locale_map_includes_automatic_styles() -> None:
    import xml.etree.ElementTree as ET

    root = ET.fromstring(ODF_CONTENT_MIXED)
    style_map = loc_mod.load_odf_style_locale_map(root)
    assert style_map["German"] == "de-DE"


def test_extract_odf_paragraph_runs_mixed_locales(tmp_path: Path) -> None:
    odt = tmp_path / "mixed.odt"
    _write_odt_with_content(odt, content=ODF_CONTENT_MIXED, styles=ODF_STYLES_EN)
    paragraphs = loc_mod.extract_odf_paragraph_runs(str(odt))
    assert len(paragraphs) == 1
    passage, runs = paragraphs[0]
    assert passage == "Hello. Guten Tag."
    assert len(runs) == 2
    assert runs[0].locale_bcp47 == "en-US"
    assert runs[1].locale_bcp47 == "de-DE"
    assert passage[runs[0].char_start : runs[0].char_end] == "Hello. "
    assert passage[runs[1].char_start : runs[1].char_end] == "Guten Tag."


def test_extract_odf_reads_headings_and_skips_tracked_deletions(tmp_path: Path) -> None:
    content = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
  <office:body><office:text>
    <text:tracked-changes>
      <text:changed-region text:id="c1"><text:deletion>
        <text:h text:outline-level="1">Old heading</text:h><text:p>five</text:p>
      </text:deletion></text:changed-region>
    </text:tracked-changes>
    <text:h text:outline-level="1">Indemnity</text:h>
    <text:p>Fee is <text:change text:change-id="c1"/>nine percent.</text:p>
  </office:text></office:body>
</office:document-content>"""
    odt = tmp_path / "redline.odt"
    _write_odt_with_content(odt, content=content, styles=ODF_STYLES_EN)
    assert [passage for passage, _runs in loc_mod.extract_odf_paragraph_runs(str(odt))] == ["Indemnity", "Fee is nine percent."]


def test_extract_odf_merges_adjacent_same_locale_runs(tmp_path: Path) -> None:
    content = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
  <office:body><office:text>
    <text:p><text:span>One </text:span><text:span>two.</text:span></text:p>
  </office:text></office:body>
</office:document-content>"""
    odt = tmp_path / "merged.odt"
    _write_odt_with_content(odt, content=content, styles=ODF_STYLES_EN)
    _passage, runs = loc_mod.extract_odf_paragraph_runs(str(odt))[0]
    assert len(runs) == 1


def test_extract_docx_paragraph_runs_mixed_locales(tmp_path: Path) -> None:
    docx = tmp_path / "mixed.docx"
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr("word/document.xml", DOCX_DOCUMENT_MIXED)
        zf.writestr("docProps/core.xml", DOCX_CORE_EN)
    paragraphs = loc_mod.extract_docx_paragraph_runs(str(docx))
    assert len(paragraphs) == 1
    passage, runs = paragraphs[0]
    assert passage == "Hello. Guten Tag."
    assert len(runs) == 2
    assert runs[0].locale_bcp47 == "en-US"
    assert runs[1].locale_bcp47 == "de-DE"


@pytest.mark.parametrize(
    "paragraph_xml, expected",
    [
        pytest.param(
            """<w:r><w:t xml:space="preserve">Fee is </w:t></w:r>
            <w:del w:id="1" w:author="A"><w:r><w:delText>five</w:delText></w:r></w:del>
            <w:ins w:id="2" w:author="A"><w:r><w:t>nine</w:t></w:r></w:ins>
            <w:r><w:t xml:space="preserve"> percent.</w:t></w:r>""",
            ["Fee is nine percent."],
            id="insertion-replaces-deletion",
        ),
        pytest.param(
            """<w:ins w:id="1" w:author="A"><w:r><w:t>Kept.</w:t></w:r>
            <w:del w:id="2" w:author="B"><w:r><w:delText>Dropped.</w:delText></w:r></w:del></w:ins>""",
            ["Kept."],
            id="deletion-inside-insertion",
        ),
        pytest.param(
            """<w:moveFrom w:id="1" w:author="A"><w:r><w:t>Moved clause.</w:t></w:r></w:moveFrom></w:p>
            <w:p><w:moveTo w:id="2" w:author="A"><w:r><w:t>Moved clause.</w:t></w:r></w:moveTo>""",
            ["Moved clause."],
            id="moved-text-only-at-destination",
        ),
        pytest.param(
            """<w:r><w:t xml:space="preserve">See </w:t></w:r>
            <w:hyperlink w:anchor="x"><w:r><w:t>Exhibit A</w:t></w:r></w:hyperlink>""",
            ["See Exhibit A"],
            id="hyperlink",
        ),
        pytest.param(
            """<w:fldSimple w:instr=" REF clause "><w:r><w:t>Section 4</w:t></w:r></w:fldSimple>
            <w:r><w:fldChar w:fldCharType="begin"/></w:r>
            <w:r><w:instrText xml:space="preserve"> REF other </w:instrText></w:r>
            <w:r><w:fldChar w:fldCharType="separate"/></w:r>
            <w:r><w:t xml:space="preserve"> and 5</w:t></w:r>
            <w:r><w:fldChar w:fldCharType="end"/></w:r>""",
            ["Section 4 and 5"],
            id="field-result-not-instruction",
        ),
        pytest.param(
            """<w:r><w:t>Body.</w:t><w:pict><w:txbxContent>
            <w:p><w:r><w:t>Text box.</w:t></w:r></w:p>
            </w:txbxContent></w:pict></w:r>""",
            ["Body.", "Text box."],
            id="text-box-is-its-own-paragraph",
        ),
        pytest.param(
            """<w:r><w:t>Body.</w:t></w:r>
            <w:del w:id="1" w:author="A"><w:r><w:pict><w:txbxContent>
            <w:p><w:r><w:t>Deleted text box.</w:t></w:r></w:p>
            </w:txbxContent></w:pict></w:r></w:del>""",
            ["Body."],
            id="deleted-text-box",
        ),
    ],
)
def test_extract_docx_paragraph_runs_reads_current_text(tmp_path: Path, paragraph_xml: str, expected: list[str]) -> None:
    docx = tmp_path / "redline.docx"
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p>{paragraph_xml}</w:p></w:body></w:document>',
        )
    assert [passage for passage, _runs in loc_mod.extract_docx_paragraph_runs(str(docx))] == expected


def test_locale_runs_for_plain_passage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loc_mod, "_langdetect_from_sample", lambda _sample: "fr-FR")
    runs = loc_mod.locale_runs_for_plain_passage("Bonjour.", fallback_doc_locale="en-US")
    assert len(runs) == 1
    assert runs[0].locale_bcp47 == "fr-FR"
    assert runs[0].char_start == 0
    assert runs[0].char_end == len("Bonjour.")


def test_extract_odf_paragraph_runs_returns_none_on_corrupt_file(tmp_path: Path) -> None:
    bad = tmp_path / "corrupt.odt"
    bad.write_bytes(b"not a valid zip file")
    assert loc_mod.extract_odf_paragraph_runs(str(bad)) is None


def test_extract_odf_paragraph_runs_returns_none_on_missing_content_xml(tmp_path: Path) -> None:
    nocontent = tmp_path / "nocontent.odt"
    with zipfile.ZipFile(nocontent, "w") as zf:
        zf.writestr("styles.xml", b"<xml/>")
    assert loc_mod.extract_odf_paragraph_runs(str(nocontent)) is None


def test_extract_docx_paragraph_runs_returns_none_on_failure(tmp_path: Path) -> None:
    assert loc_mod.extract_docx_paragraph_runs(str(tmp_path / "missing.docx")) is None

    bad_zip = tmp_path / "corrupt.docx"
    bad_zip.write_bytes(b"not a valid zip file")
    assert loc_mod.extract_docx_paragraph_runs(str(bad_zip)) is None

    no_doc_xml = tmp_path / "nodoc.docx"
    with zipfile.ZipFile(no_doc_xml, "w") as zf:
        zf.writestr("word/styles.xml", b"<xml/>")
    assert loc_mod.extract_docx_paragraph_runs(str(no_doc_xml)) is None

    bad_xml = tmp_path / "badxml.docx"
    with zipfile.ZipFile(bad_xml, "w") as zf:
        zf.writestr("word/document.xml", b"<w:document><unclosed>")
    assert loc_mod.extract_docx_paragraph_runs(str(bad_xml)) is None


def test_extract_odf_line_break_and_nested_text_box(tmp_path: Path) -> None:
    content = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
 xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0">
  <office:body><office:text>
    <text:p>Hello<text:line-break/>World</text:p>
    <text:p>Outer<draw:frame><draw:text-box><text:p>PlainBox <text:span>SpanBox</text:span></text:p></draw:text-box></draw:frame>Tail</text:p>
  </office:text></office:body>
</office:document-content>"""
    odt = tmp_path / "breaks_and_box.odt"
    _write_odt_with_content(odt, content=content, styles=ODF_STYLES_EN)
    passages = [passage for passage, _runs in loc_mod.extract_odf_paragraph_runs(str(odt))]
    assert passages == ["Hello\nWorld", "OuterTail", "PlainBox SpanBox"]


@pytest.mark.parametrize(
    "run_xml, expected",
    [
        pytest.param("<w:t>Hello</w:t><w:br/><w:t>World</w:t>", "Hello\nWorld", id="line-break"),
        pytest.param("<w:t>Line1</w:t><w:cr/><w:t>Line2</w:t>", "Line1\nLine2", id="carriage-return"),
        pytest.param("<w:t>Col1</w:t><w:tab/><w:t>Col2</w:t><w:tab/><w:t>Col3</w:t>", "Col1\tCol2\tCol3", id="interleaved-tabs"),
    ],
)
def test_extract_docx_line_breaks_and_interleaved_tabs(tmp_path: Path, run_xml: str, expected: str) -> None:
    docx = tmp_path / "breaks.docx"
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r>{run_xml}</w:r></w:p></w:body></w:document>',
        )
    assert [passage for passage, _runs in loc_mod.extract_docx_paragraph_runs(str(docx))] == [expected]
