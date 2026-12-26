# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Draw/Impress transform engine cursor formatting."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from plugin.draw.transform_engine import _apply_cursor_uno_format


def test_apply_cursor_uno_format_color_clears_char_color_theme() -> None:
    props: dict[str, Any] = {"CharColor": 0xED7D31, "CharColorTheme": 4}
    cursor = MagicMock()
    info = MagicMock()
    info.hasPropertyByName.side_effect = lambda name: name in props
    cursor.getPropertySetInfo.return_value = info
    cursor.setPropertyValue.side_effect = props.__setitem__

    assert _apply_cursor_uno_format(cursor, ".uno:Color", {"Color.Color": 0x0000FF}) is True
    assert props["CharColor"] == 0x0000FF
    assert props["CharColorTheme"] == -1
