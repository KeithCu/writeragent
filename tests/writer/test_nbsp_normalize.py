"""Unit tests for ``plugin.writer.nbsp_normalize``."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Text \xa0two spaces.", [5]),
        ("Text \xa0 three spaces.", [5]),
        ("Text \xa0 \xa0four spaces.", [5, 7]),
        ("\xa0Leading one.", [0]),
        ("\xa0 Leading two.", [0]),
        ("\xa0 \xa0Leading three.", [0, 2]),
        ("Trailing \xa0", [9]),
        ("Section 4.\xa0 The", []),
        ("Item\xa0 \xa0 \xa0 \xa0 next", []),
        ("Keep\xa0nbsp here", []),
        ("100\xa0km and\xa0more", []),
        ("Normal text.", []),
        ("", []),
    ],
)
def test_nbsp_space_offsets(text, expected):
    from plugin.writer.nbsp_normalize import nbsp_space_offsets

    assert nbsp_space_offsets(text) == expected


@pytest.mark.parametrize(
    ("text", "prev_char", "expected"),
    [
        ("Text \xa0two spaces.", "", "Text  two spaces."),
        ("Text \xa0two spaces.", ".", "Text  two spaces."),
        ("\xa0Leading one.", "", " Leading one."),
        ("\xa0Mid nbsp.", ".", "\xa0Mid nbsp."),
        ("\xa0After space.", " ", " After space."),
        ("\xa0After nbsp.", "\xa0", "\xa0After nbsp."),
        ("Keep\xa0nbsp\n\xa0Second line.", ".", "Keep\xa0nbsp\n Second line."),
        ("Section 4.\xa0 The", "", "Section 4.\xa0 The"),
        ("Trailing \xa0", "x", "Trailing  "),
    ],
)
def test_normalize_nbsp_text(text, prev_char, expected):
    from plugin.writer.nbsp_normalize import normalize_nbsp_text

    assert normalize_nbsp_text(text, prev_char=prev_char) == expected


@pytest.mark.parametrize(
    ("old_text", "new_text", "prev_char", "expected"),
    [
        ("\xa0\xa0By: Alice", "\xa0\xa0By: Bob", "", "\xa0\xa0By: Bob"),
        ("\xa0\n\xa0\xa0By: Alice\n\xa0", "\xa0\n\xa0\xa0By: Bob\n\xa0", "", "\xa0\n\xa0\xa0By: Bob\n\xa0"),
        (
            "Alpha old\n\xa0\xa0By: Firm\nBeta old",
            "Alpha new\n\xa0\xa0By: Firm\nBeta new",
            "",
            "Alpha new\n\xa0\xa0By: Firm\nBeta new",
        ),
        ("Text  two spaces.", "Text \xa0two spaces.", "", "Text  two spaces."),
        (
            "\xa0\xa0By: Alice  end",
            "\xa0\xa0By: Bob \xa0end",
            "",
            "\xa0\xa0By: Bob  end",
        ),
        ("old", "new \xa0spaces and\xa0nbsp", ".", "new  spaces and\xa0nbsp"),
    ],
)
def test_normalize_replaced_nbsp_preserves_existing_doc_nbsp(old_text, new_text, prev_char, expected):
    from plugin.writer.nbsp_normalize import normalize_replaced_nbsp

    assert normalize_replaced_nbsp(old_text, new_text, prev_char=prev_char) == expected
