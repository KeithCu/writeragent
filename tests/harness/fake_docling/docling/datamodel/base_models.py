# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pretend docling.datamodel.base_models with InputFormat and DocumentStream."""

from __future__ import annotations

from enum import Enum
from typing import BinaryIO


class InputFormat(Enum):
    PDF = "pdf"
    IMAGE = "image"


class DocumentStream:
    def __init__(self, *, name: str, stream: BinaryIO) -> None:
        self.name = name
        self.stream = stream
