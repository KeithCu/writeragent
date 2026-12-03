# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Word-style .docx and flat ODF documents for the Writer corpus and identity UNO suites.

Plain text generation, no UNO and no python-docx (LibreOffice's bundled Python does not have
it): each builder writes WordprocessingML modelled on what Word writes for that feature (not
saved by Word itself), so the documents go through LibreOffice's Word import filter.
"""

from __future__ import annotations

import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tests.testing_utils import logo_32_path
from tests.writer.redlined_contract_fixture import build_redlined_contract

OPPOSING = "Opposing Counsel"
ASSOCIATE = "Our Associate"
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_DRAWING = "http://schemas.openxmlformats.org/drawingml/2006"
_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    f'xmlns:r="{_OFFICE}/relationships" xmlns:wp="{_DRAWING}/wordprocessingDrawing" '
    f'xmlns:a="{_DRAWING}/main" xmlns:pic="{_DRAWING}/picture"'
)
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'


@dataclass(frozen=True)
class CorpusDoc:
    """One corpus document: its builder, the sentence the edit test replaces, and what import must yield."""

    name: str
    suffix: str
    write: Callable[[Path], None]
    old: str
    new: str
    redline_authors: tuple[str, ...] = ()
    redlines: tuple[tuple[str, str], ...] = ()
    tables: int = 0
    indexes: int = 0
    header_images: tuple[str, ...] = ()
    footnotes: int = 0
    endnotes: int = 0
    comments: int = 0
    bookmarks: tuple[str, ...] = ()
    sections: tuple[str, ...] = ()


class Word:
    """Run, paragraph and table markup; numbers the tracked changes of one document."""

    def __init__(self) -> None:
        self._change = 0

    def change(self, author: str) -> str:
        self._change += 1
        return f'w:id="{self._change}" w:author="{author}" w:date="2026-01-02T03:04:05Z"'

    def ins(self, author: str, text: str) -> str:
        return f"<w:ins {self.change(author)}>{run(text)}</w:ins>"

    def delete(self, author: str, text: str) -> str:
        return f'<w:del {self.change(author)}><w:r><w:delText xml:space="preserve">{text}</w:delText></w:r></w:del>'

    def deleted_mark(self, author: str) -> str:
        """Paragraph properties for a tracked deletion of the paragraph mark."""
        return f"<w:rPr><w:del {self.change(author)}/></w:rPr>"


def run(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def para(content: str, style: str = "Normal", props: str = "") -> str:
    number = '<w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr>' if style == "Clause" else ""
    return (
        f'<w:p w:rsidR="00A1B2C3"><w:pPr><w:pStyle w:val="{style}"/>{number}{props}</w:pPr>'
        f'<w:proofErr w:type="spellStart"/>{content}<w:proofErr w:type="spellEnd"/></w:p>'
    )


def field(instruction: str, shown: str) -> str:
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve"> {instruction} </w:instrText></w:r>'
        f'<w:r><w:fldChar w:fldCharType="separate"/></w:r>{shown}<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


def cell(content: str, props: str = "") -> str:
    return f'<w:tc><w:tcPr><w:tcW w:w="2400" w:type="dxa"/>{props}</w:tcPr>{para(content)}</w:tc>'


def row(*cells: str, props: str = "") -> str:
    return f"<w:tr><w:trPr>{props}</w:trPr>{''.join(cells)}</w:tr>"


def table(*rows: str) -> str:
    grid = '<w:gridCol w:w="2400"/>' * 3
    return f'<w:tbl><w:tblPr><w:tblW w:w="7200" w:type="dxa"/></w:tblPr><w:tblGrid>{grid}</w:tblGrid>{"".join(rows)}</w:tbl>'


def logo() -> str:
    return (
        '<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="720000" cy="360000"/>'
        f'<wp:docPr id="1" name="Logo" descr="Firm logo"/><a:graphic><a:graphicData uri="{_DRAWING}/picture"><pic:pic>'
        '<pic:nvPicPr><pic:cNvPr id="1" name="Logo"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="rId1"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="720000" cy="360000"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>'
    )


def table_of_contents(*headings: str) -> str:
    """The content-control wrapped TOC field Word inserts, with its cached entries."""
    entries = [run(f"{n}. {text}") + "<w:r><w:tab/></w:r>" + run("1") for n, text in enumerate(headings, 1)]
    start = (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-1" \\h \\z \\u </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
    )
    body = para(start + entries[0], "TOC1") + "".join(para(entry, "TOC1") for entry in entries[1:])
    return (
        '<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/><w:docPartUnique/></w:docPartObj></w:sdtPr>'
        f'<w:sdtContent>{body}<w:p><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p></w:sdtContent></w:sdt>'
    )


_STYLES = (
    '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault></w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Clause"/>'
    '<w:pPr><w:keepNext/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/></w:rPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="TOC1"><w:name w:val="toc 1"/><w:basedOn w:val="Normal"/></w:style>'
    '<w:style w:type="paragraph" w:styleId="Header"><w:name w:val="header"/><w:basedOn w:val="Normal"/></w:style>'
    '<w:style w:type="paragraph" w:customStyle="1" w:styleId="Clause"><w:name w:val="Clause"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:spacing w:after="120"/><w:jc w:val="both"/></w:pPr></w:style>'
)
_NUMBERING = (
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:pStyle w:val="Heading1"/><w:lvlText w:val="%1."/>'
    '<w:pPr><w:ind w:left="432" w:hanging="432"/></w:pPr></w:lvl>'
    '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/>'
    '<w:pPr><w:ind w:left="720" w:hanging="720"/></w:pPr></w:lvl></w:abstractNum>'
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
)


def write_docx(
    path: Path,
    body: str,
    *,
    header: str = "",
    footer: str = "",
    notes: dict[str, str] | None = None,
    styles: str = _STYLES,
    numbering: str = _NUMBERING,
) -> None:
    """Write a .docx. *notes* maps ``footnotes`` / ``endnotes`` / ``comments`` to that part's content."""
    # part name -> (root element, content)
    xml_parts = {"styles": ("styles", styles), "numbering": ("numbering", numbering), "settings": ("settings", "")}
    xml_parts.update({name: (name, content) for name, content in (notes or {}).items()})
    references = ""
    for name, root, content in (("header", "hdr", header), ("footer", "ftr", footer)):
        if content:
            xml_parts[name] = (root, content)
            references += f'<w:{name}Reference w:type="default" r:id="rId_{name}"/>'
    relation = f'<Relationship Id="%s" Type="{_OFFICE}/relationships/%s" Target="%s"/>'
    relations = f'<Relationships xmlns="{_PACKAGE}/relationships">%s</Relationships>'
    override = '<Override PartName="/word/%s.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.%s+xml"/>'
    page = '<w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="708" w:footer="708"/>'
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{_PACKAGE}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        + override % ("document", "document.main") + "".join(override % (name, name) for name in xml_parts) + "</Types>",
        "_rels/.rels": relations % (relation % ("rId1", "officeDocument", "word/document.xml")),
        "word/_rels/document.xml.rels": relations % "".join(relation % ("rId_" + name, name, name + ".xml") for name in xml_parts),
        "word/document.xml": f"<w:document {_NS}><w:body>{body}<w:sectPr>{references}{page}</w:sectPr></w:body></w:document>",
    }
    if header:
        parts["word/_rels/header.xml.rels"] = relations % (relation % ("rId1", "image", "media/logo.png"))
    parts.update({f"word/{name}.xml": f"<w:{root} {_NS}>{content}</w:{root}>" for name, (root, content) in xml_parts.items()})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, xml in parts.items():
            archive.writestr(name, _XML + xml)
        if header:
            archive.write(logo_32_path(), "word/media/logo.png")


_PAGE_FOOTER = para(run("Page ") + field("PAGE", run("1")), "Header")


def write_contract(path: Path, *, struck_before_heading: bool = False) -> None:
    """Numbered justified clauses, two authors' changes, a merged redlined table, a TOC and a logo header."""
    w = Word()
    struck = para(w.delete(ASSOCIATE, "This whole clause is struck."), "Clause", w.deleted_mark(ASSOCIATE))
    kept = para(run("Delivery occurs at the ") + w.delete(ASSOCIATE, "old ") + run("warehouse."), "Clause")
    body = (
        para(run("MASTER SERVICES AGREEMENT"))
        + table_of_contents("Definitions", "Services", "Fees")
        + para(run("Definitions"), "Heading1")
        + para(run("The term ") + w.delete(OPPOSING, "obsolete ") + w.ins(OPPOSING, "updated ") + run("Agreement means this document."), "Clause")
        + para(run("The Customer may ") + w.ins(ASSOCIATE, "not ") + run("assign this Agreement without consent."), "Clause")
        + para(run("Services"), "Heading1")
        + para(run("The Supplier shall deliver the Services promptly."), "Clause")
        # Reverse order triggers F1 (struck clause before Heading1).
        + (kept + struck if struck_before_heading else struck + kept)
        + para(run("Fees"), "Heading1")
        + para(run("Fees are payable within thirty days."), "Clause")
        + table(
            row(cell(run("Fee schedule"), '<w:gridSpan w:val="3"/>')),
            row(cell(run("Phase"), '<w:vMerge w:val="restart"/>'), cell(run("Design")), cell(w.delete(OPPOSING, "100") + w.ins(OPPOSING, "200"))),
            row(cell("", "<w:vMerge/>"), cell(run("Build")), cell(run("300"))),
        )
        + para(run("End of Agreement."))
    )
    write_docx(path, body, header=para(logo() + run(" Acme LLP"), "Header"), footer=_PAGE_FOOTER)


def _write_row_changes(path: Path) -> None:
    """Inserted and deleted table rows, a format change, and a deleted paragraph break."""
    w = Word()
    bold = f"<w:r><w:rPr><w:b/><w:rPrChange {w.change(OPPOSING)}><w:rPr/></w:rPrChange></w:rPr><w:t>Bolded by counsel.</w:t></w:r>"
    body = (
        table(
            row(cell(run("Item")), cell(run("Qty")), cell(run("Price"))),
            row(*(cell(w.ins(OPPOSING, text)) for text in ("New", "1", "10")), props=f"<w:ins {w.change(OPPOSING)}/>"),
            row(*(cell(w.delete(ASSOCIATE, text)) for text in ("Old", "2", "20")), props=f"<w:del {w.change(ASSOCIATE)}/>"),
            row(cell(run("Kept")), cell(run("3")), cell(run("30"))),
        )
        + para(bold)
        + para(run("First part ") + w.delete(ASSOCIATE, "tail"), props=w.deleted_mark(ASSOCIATE))
        + para(w.delete(ASSOCIATE, "head ") + run("second part."))
        + para(run("Plain closing text."))
    )
    write_docx(path, body)


def _write_notes(path: Path) -> None:
    """A footnote, endnote, comment, bookmark cross-reference, content control and one insertion."""
    w = Word()
    body = (
        para('<w:bookmarkStart w:id="50" w:name="_Ref1"/>' + run("Definitions") + '<w:bookmarkEnd w:id="50"/>', "Heading1")
        + para(run("See note") + '<w:r><w:footnoteReference w:id="2"/></w:r>' + run(" and end") + '<w:r><w:endnoteReference w:id="2"/></w:r>' + run("."), "Clause")
        + para(
            '<w:commentRangeStart w:id="0"/>' + run("Commented words") + '<w:commentRangeEnd w:id="0"/><w:r><w:commentReference w:id="0"/></w:r>'
            + w.ins(OPPOSING, " inserted") + run(" here."), "Clause")
        + para(
            run("Clause ") + field("REF _Ref1 \\h", run("Definitions")) + run(" applies from ")
            + '<w:sdt><w:sdtPr><w:alias w:val="Date"/><w:text/></w:sdtPr><w:sdtContent>' + run("1 May 2026") + "</w:sdtContent></w:sdt>" + run("."), "Clause")
        + para(run("Plain closing clause."), "Clause")
    )
    notes = {}
    for kind in ("footnote", "endnote"):
        separators = (
            f'<w:{kind} w:type="separator" w:id="0"><w:p><w:r><w:separator/></w:r></w:p></w:{kind}>'
            f'<w:{kind} w:type="continuationSeparator" w:id="1"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:{kind}>'
        )
        notes[kind + "s"] = separators + f'<w:{kind} w:id="2"><w:p><w:r><w:{kind}Ref/></w:r>{run(kind + " text.")}</w:p></w:{kind}>'
    notes["comments"] = f'<w:comment w:id="0" w:author="{OPPOSING}" w:date="2026-01-02T03:04:05Z" w:initials="OC"><w:p>{run("Please confirm.")}</w:p></w:comment>'
    write_docx(path, body, notes=notes)


def _write_letter(path: Path) -> None:
    """No tracked changes; the letterhead is a header table with the logo."""
    header = table(row(cell(logo()), cell(run("Acme LLP")), cell(run("1 High St")))) + para("", "Header")
    body = para(run("Dear Counsel,")) + para(run("We write about the agreement.")) + para(run("Yours faithfully"))
    write_docx(path, body, header=header, footer=_PAGE_FOOTER)


def _write_redlined_odf(path: Path) -> None:
    """The benchmark contract, small: redlines in a merged table and a three-paragraph deletion."""
    path.write_text(build_redlined_contract(articles=1, sections=2, clauses=8, tables=1, multi_every=12).xml, encoding="utf-8")


_SECTIONS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
    ' xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.text">'
    '<office:automatic-styles><style:style style:name="S1" style:family="section"/></office:automatic-styles><office:body><office:text>'
    "<text:p>Intro paragraph.</text:p>"
    '<text:section text:style-name="S1" text:name="Locked" text:protected="true"><text:p>Locked clause text.</text:p></text:section>'
    "<text:p>Between text.</text:p>"
    '<text:section text:style-name="S1" text:name="Secret" text:display="none"><text:p>Hidden clause text.</text:p></text:section>'
    "<text:p>Closing paragraph.</text:p></office:text></office:body></office:document>"
)


def _write_sections(path: Path) -> None:
    """One protected and one hidden section."""
    path.write_text(_SECTIONS, encoding="utf-8")


WORD_LIST_STYLES = (
    '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault></w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
    '<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:ind w:left="720"/><w:contextualSpacing/></w:pPr></w:style>'
)
_WORD_LIST_NUMBERING = (
    '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl>'
    '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2."/><w:pPr><w:ind w:left="1440" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
    '<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="hybridMultilevel"/>'
    '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="lowerRoman"/><w:lvlText w:val="(%1)"/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
    '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
)


def word_list_para(
    text: str,
    num: int | None = None,
    lvl: int = 0,
    style: str = "ListParagraph",
    *,
    props: str = "",
    content: str | None = None,
) -> str:
    numpr = f'<w:numPr><w:ilvl w:val="{lvl}"/><w:numId w:val="{num}"/></w:numPr>' if num else ""
    inner = run(text) if content is None else content
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/>{numpr}{props}</w:pPr>{inner}</w:p>'


def write_word_lists(path: Path) -> None:
    """Write a .docx with List Paragraph style, nested decimal/letter list, and lower-roman list."""
    body = (
        word_list_para("Intro", style="Normal")
        + word_list_para("First", 1)
        + word_list_para("Sub a", 1, 1)
        + word_list_para("Second", 1)
        + word_list_para("Roman one", 2)
        + word_list_para("Roman two", 2)
        + word_list_para("Closing", style="Normal")
    )
    write_docx(path, body, styles=WORD_LIST_STYLES, numbering=_WORD_LIST_NUMBERING)


def _r_props(text: str, props: str = "") -> str:
    rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
    return f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>'


def _p_simple(content: str, style: str = "Normal", ppr: str = "") -> str:
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/>{ppr}</w:pPr>{content}</w:p>'


def write_word_contract(path: Path) -> None:
    """Word contract with a _Ref bookmark, REF field, range comment, curly quotes and a tab."""
    body = (
        _p_simple('<w:bookmarkStart w:id="1" w:name="_Ref100"/>' + run("Definitions") + '<w:bookmarkEnd w:id="1"/>', "Heading1")
        + _p_simple(run("“Supplier” means ACME Corp – the seller’s parent."))
        + _p_simple(
            run("The Supplier shall deliver the Goods within ten days, subject to Clause ")
            + field("REF _Ref100 \\h", run("Definitions"))
            + run(" of this Agreement.")
        )
        + _p_simple(
            run("The Buyer shall ")
            + '<w:commentRangeStart w:id="0"/>' + run("pay the Price") + '<w:commentRangeEnd w:id="0"/><w:r><w:commentReference w:id="0"/></w:r>'
            + run(" within thirty days.")
        )
        + _p_simple(run("Name:") + "<w:r><w:tab/></w:r>" + run("John Smith"))
        + _p_simple(run("End of agreement."))
    )
    comments = '<w:comment w:id="0" w:author="Ana" w:date="2026-01-05T10:00:00Z" w:initials="A"><w:p>' + run("Check the amount.") + "</w:p></w:comment>"
    write_docx(path, body, notes={"comments": comments})


def write_word_legal_headings(path: Path) -> None:
    """Word legal numbering (Article I. / 1.1 with isLgl), unnumbered Heading 1, and direct outlineLvl."""
    styles = (
        '<w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:keepNext/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:keepNext/><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:b/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:customStyle="1" w:styleId="ClauseHead"><w:name w:val="Clause Head"/><w:basedOn w:val="Normal"/>'
        '<w:pPr><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:u w:val="single"/></w:rPr></w:style>'
    )
    numbering = (
        '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>'
        '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="upperRoman"/><w:pStyle w:val="Heading1"/><w:lvlText w:val="Article %1."/>'
        '<w:pPr><w:ind w:left="432" w:hanging="432"/></w:pPr></w:lvl>'
        '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:pStyle w:val="Heading2"/><w:isLgl/><w:lvlText w:val="%1.%2"/>'
        '<w:pPr><w:ind w:left="720" w:hanging="720"/></w:pPr></w:lvl></w:abstractNum>'
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    )
    body = (
        _p_simple(run("SERVICES AGREEMENT"))
        + _p_simple(run("Definitions"), "Heading1")
        + _p_simple(run("Interpretation rules"), "Heading2")
        + _p_simple(run("Headings do not affect interpretation."))
        + _p_simple(run("Direct outline paragraph"), "Normal", '<w:outlineLvl w:val="1"/>')
        + _p_simple(run("Custom clause head"), "ClauseHead")
        + _p_simple(run("Unnumbered heading one"), "Heading1", '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr>')
        + _p_simple(run("Fees"), "Heading1")
        + _p_simple(run("Fees are payable in thirty days."))
    )
    write_docx(path, body, styles=styles, numbering=numbering)


def write_word_shared_abstract(path: Path) -> None:
    """Two w:num sharing one abstractNum plus a third with w:lvlOverride startOverride=5."""
    numbering = (
        '<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>'
        '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/>'
        '<w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl>'
        '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2."/>'
        '<w:pPr><w:ind w:left="1440" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
        '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        '<w:num w:numId="2"><w:abstractNumId w:val="0"/></w:num>'
        '<w:num w:numId="3"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="5"/></w:lvlOverride></w:num>'
    )
    body = "".join((
        word_list_para("Intro paragraph", style="Normal"),
        word_list_para("Alpha one", 1),
        word_list_para("Alpha sub", 1, 1),
        word_list_para("Separator paragraph", style="Normal"),
        word_list_para("Beta one", 2),
        word_list_para("Beta two", 2),
        word_list_para("Beta three", 2),
        word_list_para("Middle paragraph", style="Normal"),
        word_list_para("Gamma five", 3),
        word_list_para("Gamma six", 3),
        word_list_para("Alpha continued", 1),
        word_list_para("Outro paragraph", style="Normal"),
    ))
    write_docx(path, body, styles=WORD_LIST_STYLES, numbering=numbering)


def write_word_sections(path: Path) -> None:
    """Word sections: first-page header, landscape section, continuous two-column section and page breaks."""
    w_ns = f'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="{_OFFICE}/relationships"'
    mar = '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="708" w:footer="708" w:gutter="0"/>'
    sect1 = f'<w:sectPr><w:headerReference w:type="default" r:id="rId1"/><w:headerReference w:type="first" r:id="rId2"/><w:footerReference w:type="default" r:id="rId3"/><w:pgSz w:w="11906" w:h="16838"/>{mar}<w:titlePg/></w:sectPr>'
    sect2 = f'<w:sectPr><w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>{mar}</w:sectPr>'
    sect3 = f'<w:sectPr><w:type w:val="continuous"/><w:pgSz w:w="11906" w:h="16838"/>{mar}<w:cols w:num="2" w:space="708"/></w:sectPr>'
    sect4 = f'<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgNumType w:start="1"/>{mar}</w:sectPr>'
    body = "".join((
        _p_simple(run("Title paragraph")),
        _p_simple(run("Clause one text")),
        '<w:p><w:r><w:t>Before inline break</w:t></w:r><w:r><w:br w:type="page"/></w:r><w:r><w:t>After inline break</w:t></w:r></w:p>',
        _p_simple(run("Clause three new page"), "Normal", "<w:pageBreakBefore/>"),
        _p_simple(run("Portrait last para"), "Normal", sect1),
        _p_simple(run("Landscape intro")),
        _p_simple(run("Landscape last para"), "Normal", sect2),
        _p_simple(run("Column text one")),
        _p_simple(run("Columns last para"), "Normal", sect3),
        _p_simple(run("Signature page")),
    ))
    relation = f'<Relationship Id="%s" Type="{_OFFICE}/relationships/%s" Target="%s"/>'
    relations = f'<Relationships xmlns="{_PACKAGE}/relationships">%s</Relationships>'
    override = '<Override PartName="/word/%s.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.%s+xml"/>'
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{_PACKAGE}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + override % ("document", "document.main")
        + override % ("header1", "header") + override % ("header2", "header") + override % ("footer1", "footer")
        + "</Types>",
        "_rels/.rels": relations % (relation % ("rId1", "officeDocument", "word/document.xml")),
        "word/_rels/document.xml.rels": relations % (
            relation % ("rId1", "header", "header1.xml")
            + relation % ("rId2", "header", "header2.xml")
            + relation % ("rId3", "footer", "footer1.xml")
        ),
        "word/document.xml": f"<w:document {w_ns}><w:body>{body}{sect4}</w:body></w:document>",
        "word/header1.xml": f'<w:hdr {w_ns}><w:p><w:pPr><w:tabs><w:tab w:val="right" w:pos="9026"/></w:tabs></w:pPr>'
        + run("Contract header") + "<w:r><w:tab/></w:r>" + run("Page ") + field("PAGE", run("1")) + "</w:p></w:hdr>",
        "word/header2.xml": f"<w:hdr {w_ns}>{_p_simple(run('FIRST PAGE LETTERHEAD'))}</w:hdr>",
        "word/footer1.xml": f"<w:ftr {w_ns}>{_p_simple(run('Page ') + field('PAGE', run('1')) + run(' of ') + field('NUMPAGES', run('2')))}</w:ftr>",
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, xml in parts.items():
            archive.writestr(name, _XML + xml)


def write_word_shapes(path: Path) -> None:
    """Word floating picture, wps text box, and wpg group of two text shapes."""
    ns = (
        _NS
        + ' xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
        + ' xmlns:wpg="http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"'
    )
    pic = (
        f'<a:graphic><a:graphicData uri="{_DRAWING}/picture"><pic:pic>'
        '<pic:nvPicPr><pic:cNvPr id="2" name="logo.png"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="rId1"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="360000" cy="360000"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic>'
    )

    def _anchor(doc_id: int, name: str, cx: int, cy: int, graphic: str) -> str:
        return (
            f'<w:r><w:drawing><wp:anchor distT="0" distB="0" distL="114300" distR="114300" simplePos="0" relativeHeight="25165824{doc_id}" '
            'behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1"><wp:simplePos x="0" y="0"/>'
            '<wp:positionH relativeFrom="column"><wp:posOffset>3000000</wp:posOffset></wp:positionH>'
            '<wp:positionV relativeFrom="paragraph"><wp:posOffset>100000</wp:posOffset></wp:positionV>'
            f'<wp:extent cx="{cx}" cy="{cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapSquare wrapText="bothSides"/>'
            f'<wp:docPr id="{doc_id}" name="{name}"/><wp:cNvGraphicFramePr/>{graphic}</wp:anchor></w:drawing></w:r>'
        )

    def _wsp(text: str, x: int = 0, cnv: str = "") -> str:
        box = f"<wps:txbx><w:txbxContent><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:txbxContent></wps:txbx>"
        return (
            f'<wps:wsp>{cnv}<wps:cNvSpPr txBox="1"/><wps:spPr><a:xfrm><a:off x="{x}" y="0"/><a:ext cx="1800000" cy="540000"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>'
            f'<a:ln w="9525"><a:solidFill><a:srgbClr val="000000"/></a:solidFill></a:ln></wps:spPr>{box}<wps:bodyPr/></wps:wsp>'
        )

    wps_g = '<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">%s</a:graphicData></a:graphic>'
    group_g = (
        '<a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingGroup"><wpg:wgp><wpg:cNvGrpSpPr/>'
        '<wpg:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="3600000" cy="540000"/><a:chOff x="0" y="0"/><a:chExt cx="3600000" cy="540000"/></a:xfrm></wpg:grpSpPr>'
        + _wsp("Group box A", 0, '<wps:cNvPr id="11" name="Text Box 11"/>')
        + _wsp("Group box B", 1800000, '<wps:cNvPr id="12" name="Text Box 12"/>')
        + "</wpg:wgp></a:graphicData></a:graphic>"
    )
    body = (
        _p_simple(run("Intro paragraph one."))
        + _p_simple(run("Floating picture paragraph.") + _anchor(2, "Picture 2", 360000, 360000, pic))
        + _p_simple(run("Text box HOST paragraph.") + _anchor(3, "Text Box 3", 1800000, 540000, wps_g % _wsp("Inside Word text box")))
        + _p_simple(run("Group shape paragraph.") + _anchor(4, "Group 4", 3600000, 540000, group_g))
        + _p_simple(run("Tail paragraph three."))
    )
    relation = f'<Relationship Id="%s" Type="{_OFFICE}/relationships/%s" Target="%s"/>'
    relations = f'<Relationships xmlns="{_PACKAGE}/relationships">%s</Relationships>'
    page = '<w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="708" w:footer="708"/>'
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{_PACKAGE}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": relations % (relation % ("rId1", "officeDocument", "word/document.xml")),
        "word/_rels/document.xml.rels": relations % (relation % ("rId1", "image", "media/image1.png")),
        "word/document.xml": f"<w:document {ns}><w:body>{body}<w:sectPr>{page}</w:sectPr></w:body></w:document>",
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, xml in parts.items():
            archive.writestr(name, _XML + xml)
        archive.write(logo_32_path(), "word/media/image1.png")


def write_word_run_features(path: Path) -> None:
    """Word character styles, small/all caps, vanish, highlight vs shading, underline kinds and run language."""
    styles = _STYLES + (
        '<w:style w:type="character" w:default="1" w:styleId="DefaultParagraphFont"><w:name w:val="Default Paragraph Font"/></w:style>'
        '<w:style w:type="character" w:customStyle="1" w:styleId="DefinedTerm"><w:name w:val="Defined Term"/><w:rPr><w:b/></w:rPr></w:style>'
        '<w:style w:type="character" w:customStyle="1" w:styleId="PartyName"><w:name w:val="Party Name"/></w:style>'
    )
    body = "".join((
        _p_simple(
            _r_props("The ") + _r_props("Supplier", '<w:rStyle w:val="DefinedTerm"/>')
            + _r_props(" delivers to ") + _r_props("Acme Ltd", '<w:rStyle w:val="PartyName"/>') + _r_props(".")
        ),
        _p_simple(_r_props("Caps: ") + _r_props("small caps", "<w:smallCaps/>") + _r_props(" and ") + _r_props("all caps", "<w:caps/>") + _r_props(".")),
        _p_simple(_r_props("Mark: ") + _r_props("highlighted", '<w:highlight w:val="yellow"/>') + _r_props(" and ") + _r_props("shaded", '<w:shd w:val="clear" w:color="auto" w:fill="FFFF00"/>') + _r_props(".")),
        _p_simple(_r_props("Lang: ") + _r_props("force majeure", '<w:lang w:val="fr-FR"/>') + _r_props(" and hidden ") + _r_props("secret ", "<w:vanish/>") + _r_props("end.")),
        _p_simple(_r_props("Underline: ") + _r_props("double", '<w:u w:val="double"/>') + _r_props(" and ") + _r_props("red wave", '<w:u w:val="wave" w:color="FF0000"/>') + _r_props(".")),
        _p_simple(_r_props("Final plain paragraph.")),
    ))
    write_docx(path, body, styles=styles)


def write_word_bidi(path: Path) -> None:
    """Word Arabic and Hebrew paragraphs with w:bidi, w:rtl, w:bCs, w:szCs and a bidiVisual table."""
    styles = (
        '<w:docDefaults><w:rPrDefault><w:rPr>'
        '<w:rFonts w:ascii="Liberation Serif" w:hAnsi="Liberation Serif" w:cs="Noto Naskh Arabic"/>'
        '<w:sz w:val="24"/><w:szCs w:val="24"/><w:lang w:val="en-US" w:bidi="ar-SA"/></w:rPr></w:rPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="ArabicBody"><w:name w:val="Arabic Body"/><w:basedOn w:val="Normal"/><w:pPr><w:bidi/></w:pPr></w:style>'
    )
    body = "".join((
        _p_simple(_r_props("English opening paragraph.")),
        _p_simple(_r_props("هذا نص عربي عادي.", "<w:rtl/>"), "Normal", "<w:bidi/>"),
        _p_simple(_r_props("غامق معقد", "<w:rtl/><w:bCs/><w:szCs w:val=\"32\"/>") + _r_props(" ثم نص.", "<w:rtl/>"), "ArabicBody"),
        _p_simple(_r_props("זהו טקסט בעברית.", '<w:rtl/><w:lang w:bidi="he-IL"/>'), "Normal", "<w:bidi/>"),
        '<w:tbl><w:tblPr><w:bidiVisual/><w:tblW w:w="5000" w:type="pct"/></w:tblPr><w:tblGrid><w:gridCol w:w="4000"/><w:gridCol w:w="4000"/></w:tblGrid>'
        '<w:tr><w:tc><w:p><w:pPr><w:bidi/></w:pPr>' + _r_props("الاسم", "<w:rtl/>") + '</w:p></w:tc>'
        '<w:tc><w:p><w:pPr><w:bidi/></w:pPr>' + _r_props("القيمة", "<w:rtl/>") + "</w:p></w:tc></w:tr></w:tbl>",
        _p_simple(_r_props("English closing paragraph.")),
    ))
    write_docx(path, body, styles=styles)


def write_word_cjk_ruby(path: Path) -> None:
    """Word CJK paragraphs with eastAsia font, w:ruby, emphasis dot and zh-CN run language."""
    styles = (
        '<w:docDefaults><w:rPrDefault><w:rPr>'
        '<w:rFonts w:ascii="Liberation Serif" w:hAnsi="Liberation Serif" w:eastAsia="Noto Serif CJK JP"/>'
        '<w:sz w:val="24"/><w:lang w:val="ja-JP" w:eastAsia="ja-JP"/></w:rPr></w:rPrDefault></w:docDefaults>'
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
    )
    ruby = (
        '<w:r><w:ruby><w:rubyPr><w:rubyAlign w:val="distributeSpace"/><w:hps w:val="10"/><w:hpsRaise w:val="18"/>'
        '<w:hpsBaseText w:val="24"/><w:lid w:val="ja-JP"/></w:rubyPr>'
        '<w:rt><w:r><w:rPr><w:sz w:val="10"/></w:rPr><w:t>かんじ</w:t></w:r></w:rt>'
        '<w:rubyBase><w:r><w:t>漢字</w:t></w:r></w:rubyBase></w:ruby></w:r>'
    )
    body = "".join((
        _p_simple(_r_props("English opening paragraph.")),
        _p_simple(_r_props("これは", '<w:rFonts w:hint="eastAsia"/>') + ruby + _r_props("のルビです。", '<w:rFonts w:hint="eastAsia"/>')),
        _p_simple(_r_props("傍点の文字。", '<w:rFonts w:hint="eastAsia"/><w:em w:val="dot"/>')),
        _p_simple(_r_props("中文简体段落。", '<w:rFonts w:hint="eastAsia"/><w:lang w:eastAsia="zh-CN"/>')),
        _p_simple(_r_props("English closing paragraph.")),
    ))
    write_docx(path, body, styles=styles)


def write_word_content_controls(path: Path) -> None:
    """Word inline and block content controls, FORMTEXT, REF field and footnote."""
    sdt_text = '<w:sdt><w:sdtPr><w:alias w:val="Client"/><w:tag w:val="client"/><w:id w:val="101"/><w:text/></w:sdtPr><w:sdtContent>' + run("Acme Ltd") + "</w:sdtContent></w:sdt>"
    sdt_date = (
        '<w:sdt><w:sdtPr><w:alias w:val="Signed"/><w:id w:val="103"/><w:date w:fullDate="2026-05-01T00:00:00Z">'
        '<w:dateFormat w:val="d MMMM yyyy"/><w:lid w:val="en-US"/></w:date></w:sdtPr><w:sdtContent>'
        + run("1 May 2026") + "</w:sdtContent></w:sdt>"
    )
    sdt_block = '<w:sdt><w:sdtPr><w:alias w:val="Block"/><w:id w:val="105"/></w:sdtPr><w:sdtContent>' + _p_simple(run("Block content control paragraph.")) + "</w:sdtContent></w:sdt>"
    formtext = (
        '<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:name w:val="Text1"/><w:enabled/><w:textInput/></w:ffData></w:fldChar></w:r>'
        '<w:r><w:instrText xml:space="preserve"> FORMTEXT </w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        + run("typed value") + '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )
    body = (
        _p_simple('<w:bookmarkStart w:id="50" w:name="_Ref1"/>' + run("Definitions") + '<w:bookmarkEnd w:id="50"/>', "Heading1")
        + _p_simple(run("Opening plain paragraph."))
        + _p_simple(run("SDT client ") + sdt_text + run(" signed ") + sdt_date + run(" and form ") + formtext + run(" end."))
        + sdt_block
        + _p_simple(run("See note") + '<w:r><w:footnoteReference w:id="2"/></w:r>' + run(" and clause ") + field("REF _Ref1 \\h", run("Definitions")) + run("."))
        + _p_simple(run("Plain closing paragraph."))
    )
    notes = {
        "footnotes": (
            '<w:footnote w:type="separator" w:id="0"><w:p><w:r><w:separator/></w:r></w:p></w:footnote>'
            '<w:footnote w:type="continuationSeparator" w:id="1"><w:p><w:r><w:continuationSeparator/></w:r></w:p></w:footnote>'
            '<w:footnote w:id="2"><w:p><w:r><w:footnoteRef/></w:r>' + run(" footnote text.") + "</w:p></w:footnote>"
        ),
    }
    write_docx(path, body, notes=notes)


CONTRACT = CorpusDoc(
    "contract", ".docx", write_contract, "Fees are payable within thirty days.", "Fees are payable within sixty days.",
    redline_authors=(OPPOSING, ASSOCIATE),
    redlines=(
        ("Delete", OPPOSING), ("Delete", ASSOCIATE), ("Delete", ASSOCIATE), ("Delete", OPPOSING),
        ("Insert", OPPOSING), ("Insert", ASSOCIATE), ("Insert", OPPOSING),
    ),
    tables=1, indexes=1, header_images=("Logo",), sections=("Table of Contents1",),
)
ROW_CHANGES = CorpusDoc(
    "row_changes", ".docx", _write_row_changes, "Plain closing text.", "Changed closing text.",
    redline_authors=(OPPOSING, ASSOCIATE),
    redlines=(
        ("Insert", OPPOSING), ("Insert", OPPOSING), ("Insert", OPPOSING),
        ("Delete", ASSOCIATE), ("Delete", ASSOCIATE), ("Delete", ASSOCIATE), ("Delete", ASSOCIATE),
        ("Format", OPPOSING),
    ),
    tables=1,
)
NOTES = CorpusDoc(
    "notes", ".docx", _write_notes, "Plain closing clause.", "Changed closing clause.",
    redline_authors=(OPPOSING,), redlines=(("Insert", OPPOSING),),
    footnotes=1, endnotes=1, comments=1, bookmarks=("_Ref1",),
)
LETTER = CorpusDoc("letter", ".docx", _write_letter, "We write about the agreement.", "We write about the contract.", header_images=("Logo",))
SECTIONS = CorpusDoc(
    "sections", ".fodt", _write_sections, "Closing paragraph.", "Changed paragraph.",
    sections=("Locked", "Secret"),
)
REDLINED_ODF = CorpusDoc(
    "redlined_odf", ".fodt", _write_redlined_odf, "End of Agreement.", "End of this Agreement.",
    redline_authors=(OPPOSING,),
    redlines=(("Delete", OPPOSING),) * 8 + (("Insert", OPPOSING),) * 7,
    tables=1, indexes=1, sections=("Table of Contents1",),
)
