# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Specialized Writer toolset infrastructure and delegation."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, ClassVar, cast

from plugin.doc.text_helpers import iter_elements
from plugin.framework.doc_type import (
    DOCUMENT_SERVICES,
    DRAW_DOCUMENT_SERVICE,
    IMPRESS_DOCUMENT_SERVICE,
    TEXT_DOCUMENT_SERVICE,
)
from plugin.framework.errors import make_tool_error, uno_read
from plugin.framework.tool import ToolBase, ToolSpecialBase
from plugin.framework.uno_context import supports_service
from plugin.writer.html_import import inventory_range_objects

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext
from plugin.calc.base import ToolCalcSpecialBase
from plugin.draw.base import ToolDrawFormBase, ToolDrawImageBase, ToolDrawSpecialBase, ToolDrawTableBase
from plugin.doc.visual_helpers import SHAPE_TOOL_UNO_SERVICES, without_sheet_index_off_calc
from plugin.framework.prompts import DELEGATION_MCP_HINT, DELEGATION_PUBLIC_WEB_HINT, DELEGATION_USER_FILE_DATA_HINT
from plugin.doc.specialized_catalog import FINISH_TOOL_NAME
from plugin.writer.search import LADDER_CASE_SENSITIVE_DESCRIPTION

INSERT_TARGETS: list[str] = ["beginning", "end", "selection", "full_document", "search"]


def enum_param(values: list[str], description: str, **extra: Any) -> dict[str, Any]:
    """JSON-schema string enum property."""
    return {"type": "string", "enum": list(values), "description": description, **extra}


def target_params(what: str, *, old_content_description: str | None = None, **extra: Any) -> dict[str, Any]:
    """The target + old_content + case_sensitive triple consumed by insert_at_target (target_resolver)."""
    return {
        "target": enum_param(INSERT_TARGETS, f"Where to insert {what}.", **extra),
        "old_content": {
            "type": "string",
            "description": old_content_description or "Text to find and replace if target = 'search'.",
        },
        "case_sensitive": {"type": "boolean", "description": f"For target='search': {LADDER_CASE_SENSITIVE_DESCRIPTION}"},
    }


def index_error(index: int, count: int, what: str) -> str | None:
    """Error text if 0 <= index < count fails, else None."""
    if 0 <= index < count:
        return None
    return f"Invalid index {index}. The document has {count} {what}(s)."


def grouped_text_box_error(index: str) -> dict[str, Any]:
    """Error when refusing to delete a single Word text box inside a group.

    SwUndoFlyBase::DelFly clears the shared text-box node of the whole group,
    and SvxShapeGroup::remove adds no undo and leaves the hidden frame behind.
    """
    group_index = int(index.split(".")[0])
    return make_tool_error(
        f"Shape {index} is, or holds, a Word text box inside group {group_index}. "
        f"LibreOffice cannot delete it alone without breaking the group's text boxes. "
        f"Empty a box with shape_upsert(action='edit', index='<its shape_index>', text=''), "
        f"or delete the whole group with shape_delete(index={group_index}) "
        f"(shapes toolset, delegate_to_subagent domain='shapes').",
        code="TEXT_BOX_IN_GROUP",
        shape_index=index,
        group_index=group_index,
    )


class ToolWriterSpecialBase(ToolSpecialBase):
    """Base class for all specialized Writer tools.

    Tools deriving from this base are NOT exposed directly to the main
    agent's general toolset. Instead, they are exposed only to the
    specialized sub-agent when the user delegates a task to that specific
    domain (e.g., 'tables', 'charts').
    """

    # The domain name this tool belongs to (e.g., "tables").
    # Subclasses MUST override this.
    required_core_tools: ClassVar[frozenset[str] | None] = frozenset(["get_content", "get_tree"])
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]


# --- Domain-Specific Base Classes ---


def _writer_core_tools(*extra: str) -> frozenset[str]:
    return (ToolWriterSpecialBase.required_core_tools or frozenset()) | frozenset(extra)


class ToolWriterStyleBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "styles"
    specialized_domain_description: ClassVar[str | None] = (
        "Manage and edit paragraph, character, and list styles, and set or reset direct formatting "
        "(font, size, weight, colour, alignment, spacing) on selected text, search matches, or the whole document."
    )
    required_core_tools: ClassVar[frozenset[str] | None] = _writer_core_tools("search")


class ToolWriterPageBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "page"
    specialized_domain_description: ClassVar[str | None] = "Page layout, margins, columns, headers, footers, page breaks, and text watermarks."
    # style_list(family=PageStyles) is how this sub-agent learns real page-style
    # names (a converted .docx rarely uses "Standard"). style_clone copies one
    # of those styles, including headers and footers, without a domain switch.
    required_core_tools: ClassVar[frozenset[str] | None] = _writer_core_tools("style_list", "style_clone")


class ToolWriterTextFramesBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "textframes"
    specialized_domain_description: ClassVar[str | None] = (
        "List, inspect, insert, delete, resize, re-anchor, and set the orientation of text frames."
    )


class ToolWriterSectionBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "sections"
    specialized_domain_description: ClassVar[str | None] = (
        "List, read, create, rename, and delete text sections (named blocks of whole paragraphs) "
        "and set their columns, margins, visibility, protection, or password."
    )


class ToolWriterEmbeddedBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "embedded"
    specialized_domain_description: ClassVar[str | None] = (
        "Insert a Calc spreadsheet OLE in the active Writer document only."
    )


class ToolWriterImageBase(ToolWriterSpecialBase, ToolDrawImageBase):
    specialized_domain: ClassVar[str | None] = "images"
    specialized_domain_description: ClassVar[str | None] = (
        "In-document image operations (image_list) and nearby folder images (image_list_nearby_files); "
        "generate new images or edit the selected one."
    )
    # Writer + Draw/Impress graphic hosts; ignore keeps the shared constant assignable.
    uno_services: list[str] | None = SHAPE_TOOL_UNO_SERVICES  # type: ignore[assignment]

    def get_parameters(self, doc_type: str | None = None) -> dict[str, Any] | None:
        return without_sheet_index_off_calc(cast("dict[str, Any]", self.parameters), doc_type)


class ToolWriterVisionBase(ToolWriterSpecialBase):
    """Marker for Writer delegation prompt listing (domain=vision); see plugin/vision/vision_tools.py."""

    specialized_domain: ClassVar[str | None] = "vision"
    specialized_domain_description: ClassVar[str | None] = (
        "Runs OCR on the currently selected image and inserts the recognized text, with its layout and tables, after it in the document. Use this call for OCR."
    )


class ToolWriterShapeBase(ToolWriterSpecialBase):
    """Delegate catalog row only; the tools are the ``plugin.draw.shapes`` classes, which take this class's ``required_core_tools``."""

    specialized_domain: ClassVar[str | None] = "shapes"
    specialized_domain_description: ClassVar[str | None] = (
        "Create and edit drawing shapes, connectors, groups, align/distribute layouts, and diagrams."
    )


class ToolWriterPythonBase(ToolWriterSpecialBase):
    """Marker for Writer delegation prompt listing (domain=python); see plugin/calc/python/venv.py."""

    specialized_domain: ClassVar[str | None] = "python"
    specialized_domain_description: ClassVar[str | None] = (
        "Run Python / Numpy in the user-configured venv (subprocess)."
    )


class ToolWriterChartBase(ToolWriterSpecialBase):
    """Delegate catalog row only; the tools are the ``plugin.calc.charts`` classes, which take this class's ``required_core_tools``."""

    specialized_domain: ClassVar[str | None] = "charts"
    specialized_domain_description: ClassVar[str | None] = "Create and edit data charts within the document."


class ToolWriterIndexBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "indexes"
    specialized_domain_description: ClassVar[str | None] = (
        "Tables of contents, alphabetical indexes, and native bibliography cites plus the reference table. "
        "Delegate every TOC job here as one task, including creating a TOC and editing its rows; "
        "the indexes sub-agent edits rows in place, so do not rebuild a TOC with document-content edits."
    )


class ToolWriterFieldBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "fields"
    specialized_domain_description: ClassVar[str | None] = "Manage document fields, variables, and cross-references."
    required_core_tools: ClassVar[frozenset[str] | None] = _writer_core_tools("search")


class ToolWriterCommentBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "comments"
    specialized_domain_description: ClassVar[str | None] = "List, edit, resolve, and delete document comments, and run comment task workflows."


class ToolWriterTrackingBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "tracking"
    specialized_domain_description: ClassVar[str | None] = "Manage and review tracked changes (redlines) in the document."


class ToolWriterBookmarkBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "bookmarks"
    specialized_domain_description: ClassVar[str | None] = "Manage document bookmarks and navigation points."
    required_core_tools: ClassVar[frozenset[str] | None] = _writer_core_tools("search")


class ToolWriterStructuralBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "structural"
    specialized_domain_description: ClassVar[str | None] = "Document navigation, headings, and structural summary."
    # Discussion #2029: pull page_get_objects into the structural delegate toolset
    # so the delegate can resolve physical page locations without failing over to
    # full-document reads. The tool stays tier core so main chat still exposes it.
    # section_list lives in the sections domain and is pulled in here so structural
    # navigation can still list sections without a second tool definition.
    required_core_tools: ClassVar[frozenset[str] | None] = _writer_core_tools("page_get_objects", "section_list")


class ToolWriterTableBase(ToolWriterSpecialBase, ToolDrawTableBase):
    specialized_domain: ClassVar[str | None] = "tables"
    specialized_domain_description: ClassVar[str | None] = "Read and edit table structure and cell contents (rows, columns, cells; merge and split cells)."
    # Writer + Draw/Impress table hosts; ignore keeps the union assignable across mixins.
    uno_services: list[str] | None = [  # type: ignore[assignment]
        TEXT_DOCUMENT_SERVICE,
        DRAW_DOCUMENT_SERVICE,
        IMPRESS_DOCUMENT_SERVICE,
    ]


class ToolWriterFootnoteBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "footnotes"
    specialized_domain_description: ClassVar[str | None] = "Create and manage footnotes and endnotes."
    required_core_tools: ClassVar[frozenset[str] | None] = _writer_core_tools("search")


class ToolWriterFormBase(ToolWriterSpecialBase, ToolCalcSpecialBase, ToolDrawFormBase):
    """Form tools for Writer, Calc, and Draw/Impress (single ``specialized_domain``; union ``uno_services`` owned here)."""

    # Same key on both ToolWriterSpecialBase / ToolCalcSpecialBase; explicit ClassVar for checkers.
    specialized_domain: ClassVar[str | None] = "forms"
    specialized_domain_description: ClassVar[str | None] = "Create and manage form templates and UI controls."
    # One registration per tool name serves Writer, Calc, and Draw/Impress, and the
    # delegate catalog checks only this class.
    uno_services: list[str] | None = list(DOCUMENT_SERVICES)  # type: ignore[assignment]


class ToolMcpDomainBase(ToolWriterSpecialBase, ToolCalcSpecialBase, ToolDrawSpecialBase):
    """Owns no tools; the delegate gateway builds them per call (``mcp_domain_tools``); ``specialized_domain_available`` hides the row without a server."""

    # Sidebar chat only; WriterAgent's own MCP server never offers this domain (see tool.py tier docs).
    tier: str = "chat"
    specialized_domain: ClassVar[str | None] = "mcp"
    specialized_domain_description: ClassVar[str | None] = DELEGATION_MCP_HINT
    required_core_tools: ClassVar[frozenset[str] | None] = frozenset()
    uno_services: list[str] | None = list(DOCUMENT_SERVICES)  # type: ignore[assignment]


class ToolWriterWebResearchBase(ToolWriterSpecialBase):
    # Sidebar chat only; MCP clients never see this domain.
    tier: str = "chat"
    specialized_domain: ClassVar[str | None] = "web_research"
    specialized_domain_description: ClassVar[str | None] = f"{DELEGATION_PUBLIC_WEB_HINT}: public facts you cannot answer yourself"


class ToolWriterDocumentResearchBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "document_research"
    specialized_domain_description: ClassVar[str | None] = (
        f"{DELEGATION_USER_FILE_DATA_HINT}; one delegation for file(s), matching descriptions; "
        "searches only the user's own files; answer public facts yourself"
    )


class ToolWriterMailMergeBase(ToolWriterSpecialBase):
    specialized_domain: ClassVar[str | None] = "mail_merge"
    specialized_domain_description: ClassVar[str | None] = "Configure data sources, insert database merge fields, and execute mail merge jobs."
    required_core_tools: ClassVar[frozenset[str] | None] = _writer_core_tools("search")


class SpecializedWorkflowFinished(ToolBase):
    """Inner specialized agent's final-answer tool.
    Mimics the built-in 'final_answer' tool of smolagents for specialized sub-agents.
    """

    name: str | None = FINISH_TOOL_NAME
    description: str = "Provides a final answer to the given task and exits the specialized toolset mode."
    # `answer` has no "type" so the inner smolagents adapter (`to_smol_inputs`,
    # specialized style) treats it as "any" and accepts an object or list instead
    # of failing the finish call. The request schema still asks for a string
    # because `get_tool_json_schema` maps "any" to "string".
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "answer": {"description": "Final answer in plain text: a short summary of what was done or found."},
        },
        "required": ["answer"],
    }
    tier: str = "specialized_control"
    # Not a document write: it only clears the active domain. Without the flag,
    # name-based detection counts it as a mutation and a read-only
    # document_research target refuses the exit tool.
    is_mutation: bool | None = False
    is_final_answer_tool: bool = True

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        answer = kwargs["answer"]
        # Callers expect text: document_research returns str(answer), and the main
        # model reads it. JSON keeps a structured answer readable; str() would give
        # a Python repr. A null answer is the same as an empty one.
        if answer is None:
            text = ""
        elif isinstance(answer, str):
            text = answer
        else:
            text = json.dumps(answer, ensure_ascii=False, default=str)
        return {"status": "ok", "finished": True, "answer": text, "message": "Specialized task complete. Normal toolset restored."}


_PLAIN_TEXT_CHAR_PROPS = (
    "CharWeight",
    "CharPosture",
    "CharUnderline",
    "CharColor",
    "CharBackColor",
    "CharHeight",
    "CharFontName",
    "CharStrikeout",
    "CharEscapement",
    "CharCaseMap",
    "CharShadowed",
    "CharContoured",
)


def plain_text_blockers(
    doc: Any,
    text_obj: Any,
    *,
    check_paragraphs: bool = True,
    check_formatting: bool = True,
) -> list[str]:
    """Return human-readable labels for content in *text_obj* that is more than plain text."""
    blockers: list[str] = [
        obj.label
        for obj in inventory_range_objects(
            doc,
            text_obj,
            check_sections=False,
            check_portions=True,
            include_paragraph_anchored=True,
        )
    ]
    enum = uno_read(lambda: text_obj.createEnumeration(), None)
    if enum is None:
        return list(dict.fromkeys(blockers))
    para_count = 0
    for elem in iter_elements(enum):
        if supports_service(elem, "com.sun.star.text.TextTable"):
            blockers.append("a nested table")
            continue
        para_count += 1
        if uno_read(lambda: bool(elem.getPropertyValue("NumberingIsNumber")), False):
            blockers.append("list numbering")
        if not check_formatting:
            continue
        for prop in _PLAIN_TEXT_CHAR_PROPS:
            if uno_read(lambda: elem.getPropertyState(prop).value == "DIRECT_VALUE", False):
                blockers.append("character formatting")
                break
        p_enum = uno_read(lambda: elem.createEnumeration(), None)
        if p_enum is None:
            continue
        for portion in iter_elements(p_enum):
            ptype = uno_read(lambda: portion.TextPortionType, "Text")
            if ptype == "LineBreak":
                blockers.append("a line break")
            elif ptype == "Text":
                if uno_read(lambda: bool(portion.getPropertyValue("HyperLinkURL")), False):
                    blockers.append("a hyperlink")
                if uno_read(lambda: bool(portion.getPropertyValue("CharStyleName")), False):
                    blockers.append("a character style")
                for prop in _PLAIN_TEXT_CHAR_PROPS:
                    if uno_read(lambda: portion.getPropertyState(prop).value == "DIRECT_VALUE", False):
                        blockers.append("character formatting")
                        break
    if check_paragraphs and para_count > 1:
        blockers.insert(0, "multiple paragraphs")
    return list(dict.fromkeys(blockers))
