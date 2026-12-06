# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Replace refusals (plugin/writer/replace_refusals.py). No LibreOffice."""
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import ToolExecutionError
from plugin.writer import review_authors
from plugin.writer.replace_refusals import FormatChangeGuard


def test_format_change_guard_refuses_foreign_and_tracks_own():
    """The guard raises MATCH_CROSSES_FORMAT_CHANGE for another author's Format redline and flags the agent's own."""
    doc = MagicMock()
    ranges = [MagicMock()]
    guard = FormatChangeGuard(doc)
    with patch("plugin.writer.replace_refusals.redline_authors_per_range", return_value=[set()]):
        guard(ranges)
    assert guard.own is False

    with patch("plugin.writer.replace_refusals.redline_authors_per_range", return_value=[{review_authors.INSERT_AUTHOR}]):
        guard(ranges)
    assert guard.own is True

    with patch("plugin.writer.replace_refusals.redline_authors_per_range", return_value=[{"Bob"}]):
        with pytest.raises(ToolExecutionError) as exc:
            guard(ranges)
    assert exc.value.code == "MATCH_CROSSES_FORMAT_CHANGE"
