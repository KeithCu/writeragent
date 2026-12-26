# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the synthetic benchmark document builder and canonicalizer in :mod:`tests.edit_checks.bench_speed`."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.edit_checks.bench_speed import (
    BIG_SPEC,
    MEDIUM_SPEC,
    build_bench_fodt,
    fodt_canonical_digest,
    format_report,
    main,
)

_NS = {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
}


def test_build_bench_fodt_medium_and_big_counts() -> None:
    for spec, expected_tables, para_range in (
        (MEDIUM_SPEC, 5, (340, 370)),
        (BIG_SPEC, 150, (2250, 2350)),
    ):
        xml_text = build_bench_fodt(spec)
        root = ET.fromstring(xml_text)
        body = root.find(".//office:body/office:text", _NS)
        assert body is not None

        tables = body.findall(".//table:table", _NS)
        assert len(tables) == expected_tables

        # Exclude annotation/note internal paragraphs when checking body+table paragraph count.
        all_paras = body.findall(".//text:p", _NS) + body.findall(".//text:h", _NS)
        assert para_range[0] <= len(all_paras) <= para_range[1], f"{spec.name}: {len(all_paras)}"
        assert len(body.findall(".//text:bookmark-start", _NS)) == spec.bookmarks
        assert len(body.findall(".//office:annotation", _NS)) == spec.comments
        assert len(body.findall(".//text:note", _NS)) == spec.footnotes


def test_fodt_canonical_digest_ignores_noise_but_catches_content_change(tmp_path: Path) -> None:
    base_xml = build_bench_fodt(MEDIUM_SPEC)
    noisy_xml = base_xml.replace(
        "<office:body>",
        "<office:meta><meta:editing-cycles xmlns:meta='urn:oasis:names:tc:opendocument:xmlns:meta:1.0'>9</meta:editing-cycles></office:meta>"
        "<office:settings><config:config-item xmlns:config='urn:oasis:names:tc:opendocument:xmlns:config:1.0' config:name='View'>1</config:config-item></office:settings>"
        "<office:body>",
    )
    edited_xml = base_xml.replace("zephyr", "quartz", 1)

    p_base = tmp_path / "base.fodt"
    p_noisy = tmp_path / "noisy.fodt"
    p_edited = tmp_path / "edited.fodt"
    p_base.write_text(base_xml, encoding="utf-8")
    p_noisy.write_text(noisy_xml, encoding="utf-8")
    p_edited.write_text(edited_xml, encoding="utf-8")

    d_base, _ = fodt_canonical_digest(str(p_base))
    d_noisy, _ = fodt_canonical_digest(str(p_noisy))
    d_edited, _ = fodt_canonical_digest(str(p_edited))
    assert d_base == d_noisy
    assert d_base != d_edited


def test_format_report_marks_unmeasured_edit_as_na() -> None:
    def _row(doc: str, snap: float, *, measured: bool) -> dict[str, object]:
        return {
            "doc": doc,
            "paragraphs": 27 if doc == "small" else 2307,
            "tables": 2 if doc == "small" else 150,
            "orig_snap_s": snap,
            "styles_only_s": 0.1,
            "body_rest_s": snap - 0.1,
            "phys_styles_s": 0.05,
            "fast_snap_s": snap / 2.0,
            "fast_phys_snap_s": snap / 2.5,
            "parity_ok": True,
            "snap_digest": "abcd",
            "fodt": {"export_s": 0.04, "parse_s": 0.01, "total_s": 0.05},
            "odt_io_s": 0.3,
            "odt_snap_s": snap,
            "docx_io_s": 0.3,
            "docx_snap_s": snap,
            "save_both_orig_s": 0.6 + 2.0 * snap,
            "save_both_fodt_s": 0.7,
            "one_edit_s": 0.6 + 4.0 * snap,
            "one_edit_measured": measured,
            "one_edit_failures": [],
        }

    report = format_report(
        {
            "urp": [_row("small", 1.5, measured=True), _row("big", 40.0, measured=False)],
            "inproc": [_row("small", 0.1, measured=True), _row("big", 1.7, measured=True)],
        }
    )
    edit_line = next(line for line in report.splitlines() if line.startswith("1-edit failures"))
    assert "0/0" in edit_line
    assert "n/a/0" in edit_line
    # The projected big-document time is marked; the measured small one is not.
    urp_edit_line = next(line for line in report.splitlines() if line.startswith("Baseline URP: 1 edit"))
    assert [cell.strip() for cell in urp_edit_line.split("|")[1:]] == ["6.600s", "n/a", "~160.600s"]
    assert "~160.600s" in urp_edit_line
    assert "6.600s" in urp_edit_line
    assert "~6.600s" not in urp_edit_line


def test_main_rejects_unknown_doc_size() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--docs", "large"])
    assert exc.value.code == 2
