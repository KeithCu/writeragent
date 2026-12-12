# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared HTTP client package.

Callers import submodules directly (for example ``plugin.framework.client.requests``
or ``from plugin.framework.client import model_fetcher``). Loading this package
must not import ``llm_client`` or other WriterAgent-only modules (LibrePy and
LibreHarper ship this file).

Host embeddings, folder FTS, and langdetect RPC are not this HTTP client.
They live next to their callers (``plugin.embeddings``, ``plugin.writer.locale``).
"""
