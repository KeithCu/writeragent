# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for document research MCP helpers (no LibreOffice required)."""

import pytest

from plugin.chatbot.agent_manual import list_topics
from plugin.doc.document_research_tools import GetGuidance, ListOpenDocuments


def test_list_open_documents_does_not_require_a_document():
    # Live finding (2026-06-28): the MCP no-document gate blocks tools whose `requires_document`
    # is the default True. document_list_open must work with no document open.
    assert ListOpenDocuments.requires_document is False


@pytest.mark.parametrize("doc_type", ["calc", "draw"])
def test_manual_read_description_names_no_topic_the_type_lacks(doc_type: str) -> None:
    desc = GetGuidance().get_description(doc_type)
    writer_only = set(list_topics("writer")) - set(list_topics(doc_type))
    assert writer_only
    for topic in writer_only:
        assert topic.replace("-", " ") not in desc


def test_doc_helpers_do_not_import_mcp_protocol():
    """Calling manual_read's clock path and importing find_tools_tool must not load mcp_protocol."""
    import subprocess
    import sys

    # A fresh interpreter does not inherit the parent's headless uno/com.sun.star stubs.
    code = (
        "import sys; import tests.conftest; "
        "import plugin.doc.document_research_tools as drt; "
        "import plugin.doc.find_tools_tool; "
        "from plugin.framework.tool import ToolContext; "
        "res = drt.GetGuidance().execute(ToolContext(ctx=None, doc=None, doc_type=None, services=None, caller='mcp')); "
        "assert 'current_local_datetime' in res; "
        "assert 'plugin.mcp_server.mcp_protocol' not in sys.modules, list(m for m in sys.modules if 'mcp_server' in m)"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr or res.stdout
