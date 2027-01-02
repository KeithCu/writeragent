# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.embeddings.embeddings_fs."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from plugin.embeddings import embeddings_fs


def test_embeddings_fs_import_stays_uno_free():
    """url_utils must stay UNO-free so embeddings extract can import it."""
    import subprocess
    import sys

    code = (
        "import plugin.embeddings.embeddings_fs, plugin.framework.url_utils, sys; "
        "assert 'uno' not in sys.modules"
    )
    subprocess.check_call([sys.executable, "-c", code])


def test_content_hash_stable():
    assert embeddings_fs.content_hash("  hello  ") == embeddings_fs.content_hash("hello")


def test_extract_writer_paragraphs_from_odt(tmp_path: Path):
    odt = tmp_path / "doc.odt"
    content_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
  <office:body><office:text>
    <text:p>First paragraph</text:p>
    <text:p>   </text:p>
    <text:p>Second</text:p>
  </office:text></office:body>
</office:document-content>"""
    with zipfile.ZipFile(odt, "w") as zf:
        zf.writestr("content.xml", content_xml)
    texts = embeddings_fs.extract_writer_paragraphs(str(odt))
    assert texts == ["First paragraph", "Second"]


def test_extract_writer_paragraphs_fodt(tmp_path: Path):
    fodt = tmp_path / "doc.fodt"
    fodt.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
<text:p>Flat body</text:p>
</office:document>""",
        encoding="utf-8",
    )
    assert embeddings_fs.extract_writer_paragraphs(str(fodt)) == ["Flat body"]


@pytest.mark.parametrize("with_styles", [True, False], ids=["with-styles", "without-styles"])
def test_paragraph_chunks_from_path(tmp_path: Path, with_styles: bool):
    odt = tmp_path / "a.odt"
    content_xml = b"""<?xml version="1.0"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
<office:body><office:text><text:p>Body</text:p></office:text></office:body>
</office:document-content>"""
    styles_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0">
  <office:styles>
    <style:default-style style:family="paragraph">
      <style:text-properties fo:language="de" fo:country="DE"/>
    </style:default-style>
  </office:styles>
</office:document-styles>"""
    with zipfile.ZipFile(odt, "w") as zf:
        zf.writestr("content.xml", content_xml)
        if with_styles:
            zf.writestr("styles.xml", styles_xml)
    chunks = embeddings_fs.paragraph_chunks_from_path(str(odt))
    assert len(chunks) == 1
    assert chunks[0].text == "Body"
    assert chunks[0].para_index == 0
    assert chunks[0].doc_url.startswith("file:///")


def test_path_uses_prose_chunking_by_extension():
    assert embeddings_fs.path_uses_prose_chunking("/tmp/doc.odt") is True
    assert embeddings_fs.path_uses_prose_chunking("/tmp/notes.txt") is True
    assert embeddings_fs.path_uses_prose_chunking("/tmp/doc.md") is True
    assert embeddings_fs.path_uses_prose_chunking("/tmp/Budget.ods") is False
    assert embeddings_fs.path_uses_prose_chunking("/tmp/deck.odp") is False
def test_guess_indexable_paths_includes_ods_and_office(tmp_path: Path):
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "notes.md").write_text("hello", encoding="utf-8")
    (tmp_path / "budget.xlsx").write_bytes(b"placeholder")
    odt = tmp_path / "doc.odt"
    content_xml = b"""<?xml version="1.0"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
<office:body><office:text><text:p>x</text:p></office:text></office:body>
</office:document-content>"""
    with zipfile.ZipFile(odt, "w") as zf:
        zf.writestr("content.xml", content_xml)
    (tmp_path / "Budget.ods").write_bytes(b"placeholder")
    (tmp_path / "deck.odp").write_bytes(b"placeholder")
    entries = embeddings_fs.guess_indexable_paths(str(tmp_path))
    names = sorted(entry.name for entry in entries)
    assert names == ["Budget.ods", "budget.xlsx", "deck.odp", "doc.odt", "notes.md", "notes.txt"]


def test_guess_indexable_paths_skips_office_lock_files(tmp_path: Path):
    (tmp_path / "report.docx").write_bytes(b"placeholder")
    for lock_name in ("~$report.docx", "~$budget.xlsx", "~$deck.pptx", "~$old.doc"):
        (tmp_path / lock_name).write_bytes(b"lock")
    entries = embeddings_fs.guess_indexable_paths(str(tmp_path))
    assert [entry.name for entry in entries] == ["report.docx"]


def test_paragraph_chunks_from_txt(tmp_path: Path):
    path = tmp_path / "notes.txt"
    path.write_text("Alpha paragraph", encoding="utf-8")
    chunks = embeddings_fs.paragraph_chunks_from_path(str(path))
    assert len(chunks) == 1
    assert chunks[0].text == "Alpha paragraph"
    assert chunks[0].doc_url.endswith("/notes.txt")


def test_extract_indexable_passage_runs_mixed_odt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    content_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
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
    styles_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0">
  <office:styles>
    <style:default-style style:family="paragraph">
      <style:text-properties fo:language="en" fo:country="US"/>
    </style:default-style>
  </office:styles>
</office:document-styles>"""
    odt = tmp_path / "mixed.odt"
    with zipfile.ZipFile(odt, "w") as zf:
        zf.writestr("content.xml", content_xml)
        zf.writestr("styles.xml", styles_xml)

    seen: list[str | None] = []

    def _fake_split(_text: str, locale: str = "en@ss=standard") -> list[tuple[int, int, str]]:
        seen.append(locale)
        return [(0, len(_text), _text)]

    monkeypatch.setattr("plugin.embeddings.embeddings_split.split_passage_to_sentences", _fake_split)
    chunks = embeddings_fs.paragraph_chunks_from_path(str(odt))
    assert len(chunks) >= 2
    assert "en@ss=standard" in seen
    assert "de_DE@ss=standard" in seen


def test_txt_uses_per_paragraph_langdetect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "notes.txt"
    path.write_text("First.\n\nSecond.", encoding="utf-8")
    calls: list[str] = []

    def _fake_langdetect(sample: str) -> str | None:
        calls.append(sample)
        return "de-DE" if "Second" in sample else "en-US"

    monkeypatch.setattr("plugin.embeddings.embeddings_locale._langdetect_from_sample", _fake_langdetect)
    runs_by_para = embeddings_fs.extract_indexable_passage_runs(str(path))
    assert len(runs_by_para) == 2
    assert runs_by_para[0][1][0].locale_bcp47 == "en-US"
    assert runs_by_para[1][1][0].locale_bcp47 == "de-DE"
    assert "First." in calls
    assert "Second." in calls


def test_paragraph_chunks_from_md(tmp_path: Path):
    path = tmp_path / "notes.md"
    path.write_text("Alpha markdown\n\nBeta markdown", encoding="utf-8")
    chunks = embeddings_fs.paragraph_chunks_from_path(str(path))
    assert len(chunks) == 2
    assert chunks[0].text == "Alpha markdown"
    assert chunks[1].text == "Beta markdown"
    assert chunks[0].doc_url.endswith("/notes.md")


def test_extract_writer_paragraphs_returns_none_on_corrupt_odt(tmp_path: Path):
    corrupt = tmp_path / "bad.odt"
    corrupt.write_bytes(b"not a zip file")
    assert embeddings_fs.extract_writer_paragraphs(str(corrupt)) is None


def test_indexable_chunks_from_path_skips_corrupt_odt(tmp_path: Path):
    corrupt = tmp_path / "bad.odt"
    corrupt.write_bytes(b"not a zip file")
    count, chunks = embeddings_fs.indexable_chunks_from_path(str(corrupt))
    assert count == 0
    assert chunks is None


def test_indexable_chunks_from_path_extracts_prose_once(tmp_path: Path, monkeypatch):
    doc_path = tmp_path / "sample.odt"
    doc_path.write_bytes(b"placeholder")
    monkeypatch.setattr(
        embeddings_fs,
        "extract_indexable_passages",
        lambda _path: (_ for _ in ()).throw(AssertionError("should not extract passages separately")),
    )
    monkeypatch.setattr(
        embeddings_fs,
        "extract_indexable_passage_runs",
        lambda _path: [("Hello world.", [embeddings_fs.LocaleTextRun(0, 12, "en-US")])],
    )
    monkeypatch.setattr(
        "plugin.embeddings.embeddings_locale.resolve_document_locale_bcp47",
        lambda _path, body_sample="": "en-US",
    )
    count, chunks = embeddings_fs.indexable_chunks_from_path(str(doc_path))
    assert count == 1
    assert chunks is not None and len(chunks) == 1
    assert chunks[0].text == "Hello world."
