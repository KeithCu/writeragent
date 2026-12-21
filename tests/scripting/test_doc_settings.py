# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the helper-side document settings block (plugin.scripting.venv.doc_settings)."""

from __future__ import annotations

import datetime as dt

import pytest

from plugin.scripting.venv.doc_settings import DEFAULTS, DocSettings, doc_settings, reset_doc_settings, set_doc_settings


def test_defaults_count_serials_from_1899_12_30() -> None:
    assert DEFAULTS.serial_offset == dt.date(1899, 12, 30).toordinal()
    assert doc_settings() is DEFAULTS


def test_from_wire_keeps_known_keys_and_ignores_the_rest() -> None:
    s = DocSettings.from_wire({"null_date": [1904, 1, 1], "search": "rx", "ignore_case": False, "locale": "de-DE", "months": ["Januar"]})
    assert (s.null_date, s.search, s.ignore_case, s.locale) == ((1904, 1, 1), "rx", False, "de-DE")
    assert s.serial_offset == dt.date(1904, 1, 1).toordinal()


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(None, id="none"),
        pytest.param("w", id="not_a_dict"),
        pytest.param({"null_date": [1904, 13, 1]}, id="bad_date"),
        pytest.param({"null_date": [2147483648, 1, 1]}, id="year_overflow"),
        pytest.param({"null_date": "1904-01-01"}, id="date_as_text"),
        pytest.param({"ignore_case": 0}, id="int_for_bool"),
        pytest.param({"search": 1}, id="number_for_search"),
    ],
)
def test_from_wire_falls_back_to_the_default_for_malformed_values(raw) -> None:
    assert DocSettings.from_wire(raw) == DEFAULTS


def test_set_and_reset_restore_the_previous_settings() -> None:
    token = set_doc_settings(DocSettings(search="p"))
    assert doc_settings().search == "p"
    reset_doc_settings(token)
    assert doc_settings() is DEFAULTS


def test_init_digest_changes_only_for_non_default_settings() -> None:
    assert DEFAULTS.init_digest("abc") == "abc"
    assert DocSettings.from_wire({"months": ["Januar"]}).init_digest("abc") == "abc"
    d1904 = DocSettings(null_date=(1904, 1, 1)).init_digest("abc")
    assert d1904 != "abc" and d1904 == DocSettings(null_date=(1904, 1, 1)).init_digest("abc")
