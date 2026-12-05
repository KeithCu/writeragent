# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Search argument checks."""
def test_parse_non_negative_int():
    from plugin.writer.search_options import parse_non_negative_int

    # None returns None, None
    assert parse_non_negative_int(None) == (None, None)

    # Without coerce: only strict non-negative int
    assert parse_non_negative_int(0) == (0, None)
    assert parse_non_negative_int(2) == (2, None)
    assert parse_non_negative_int(-1) == (None, "occurrence must be a non-negative integer.")
    assert parse_non_negative_int("2") == (None, "occurrence must be a non-negative integer.")
    assert parse_non_negative_int(1.0) == (None, "occurrence must be a non-negative integer.")
    assert parse_non_negative_int("") == (None, "occurrence must be a non-negative integer.")
