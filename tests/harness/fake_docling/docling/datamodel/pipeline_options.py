# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pretend docling.datamodel.pipeline_options with only what vision_docling uses."""

from __future__ import annotations

from enum import Enum
from types import SimpleNamespace
from typing import Any


class OcrMode(Enum):
    DEFAULT = "default"
    FULL_PAGE = "full_page"


class TableFormerMode(Enum):
    ACCURATE = "accurate"


class RapidOcrOptions:
    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


class AcceleratorOptions:
    def __init__(self, *, num_threads: int = 0) -> None:
        self.num_threads = num_threads


class PdfPipelineOptions:
    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)
        self.images_scale = 1.0
        self.document_timeout: float | None = None
        self.artifacts_path: str | None = None
        self.do_formula_enrichment = False
        self.do_code_enrichment = False
        self.accelerator_options: AcceleratorOptions | None = None
        self.ocr_options: Any = None
        self.table_structure_options = SimpleNamespace(mode=None, do_cell_matching=False)
        self.layout_options = SimpleNamespace(create_orphan_clusters=False, model_spec=None)
