# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the app-agnostic blind-spot prober and report in :mod:`tests.edit_checks.blind_spots`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tests.edit_checks.blind_spots import (
    EXCLUDED_GROUPS,
    ExcludedGroup,
    KindReport,
    excluded_reason,
    format_report,
    probe_examples,
    probe_object,
    unaccounted_not_seen,
)


@dataclass
class _FakeProp:
    Name: str
    Attributes: int = 0


class _FakePropInfo:
    def __init__(self, props: list[_FakeProp]) -> None:
        self._props = props

    def getProperties(self) -> tuple[_FakeProp, ...]:
        return tuple(self._props)


class _FakeUnoObj:
    def __init__(
        self,
        values: dict[str, Any],
        *,
        readonly: set[str] | None = None,
        reject_write: set[str] | None = None,
        ignore_write: set[str] | None = None,
        fail_read: set[str] | None = None,
    ) -> None:
        self.values = dict(values)
        self._readonly = readonly or set()
        self._reject_write = reject_write or set()
        self._ignore_write = ignore_write or set()
        self._fail_read = fail_read or set()
        self.write_log: list[tuple[str, Any]] = []

    def getPropertySetInfo(self) -> _FakePropInfo:
        props = [
            _FakeProp(name, Attributes=16 if name in self._readonly else 0)
            for name in self.values
        ]
        return _FakePropInfo(props)

    def getPropertyValue(self, name: str) -> Any:
        if name in self._fail_read:
            raise RuntimeError(f"cannot read {name}")
        return self.values[name]

    def setPropertyValue(self, name: str, value: Any) -> None:
        self.write_log.append((name, value))
        if name in self._reject_write:
            raise ValueError(f"cannot write {name}")
        if name in self._ignore_write:
            return
        self.values[name] = value


def test_probe_object_classifies_properties_and_restores_values() -> None:
    obj = _FakeUnoObj(
        {
            "SeenInt": 10,
            "SeenBool": False,
            "SeenStr": "abc",
            "MissedInt": 20,
            "MissedStr": "",
            "ReadOnlyProp": 99,
            "RecordChanges": False,
            "ShowChanges": True,
            "RejectWrite": 5,
            "IgnoreWrite": 7,
            "FailRead": 3,
            "StructProp": object(),
            "VoidProp": None,
        },
        readonly={"ReadOnlyProp"},
        reject_write={"RejectWrite"},
        ignore_write={"IgnoreWrite"},
        fail_read={"FailRead"},
    )
    snap_calls = 0

    def snap(_doc: Any) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        return {
            "SeenInt": obj.values["SeenInt"],
            "SeenBool": obj.values["SeenBool"],
            "SeenStr": obj.values["SeenStr"],
        }

    report, _base = probe_object("sample", obj, None, snap)

    assert report.kind == "sample"
    assert report.seen == ("SeenBool", "SeenInt", "SeenStr")
    assert report.not_seen == ("MissedInt", "MissedStr")
    assert report.could_not_change == ("FailRead", "IgnoreWrite", "RejectWrite")
    assert report.not_tried == ("RecordChanges", "ShowChanges", "StructProp", "VoidProp")

    # All mutated properties are restored to their original values.
    assert obj.values["SeenInt"] == 10
    assert obj.values["SeenBool"] is False
    assert obj.values["SeenStr"] == "abc"
    assert obj.values["MissedInt"] == 20
    assert obj.values["MissedStr"] == ""

    # Track-changes switches and read-only properties are never written.
    written_names = {name for name, _val in obj.write_log}
    assert "RecordChanges" not in written_names
    assert "ShowChanges" not in written_names
    assert "ReadOnlyProp" not in written_names

    # Numbers got +350, booleans flipped, strings changed.
    assert ("SeenInt", 360) in obj.write_log
    assert ("SeenBool", True) in obj.write_log
    assert ("SeenStr", "abc_probe") in obj.write_log
    assert ("MissedStr", "probe_value") in obj.write_log

    # Snapshot count optimization: 1 initial + 2 per seen (3*2=6) + 1 per not_seen (2*1=2) = 9.
    assert snap_calls == 9


def test_probe_examples_reuses_baseline_and_skips_resnapshot_on_miss() -> None:
    obj_a = _FakeUnoObj({"Missed1": 1, "Missed2": 2, "Missed3": 3})
    obj_b = _FakeUnoObj({"Seen1": 10, "Missed4": 4})
    snap_calls = 0

    def snap(_doc: Any) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        return {"Seen1": obj_b.values["Seen1"]}

    reports = probe_examples(None, snap, [("kind_a", obj_a), ("kind_b", obj_b)])
    assert [r.kind for r in reports] == ["kind_a", "kind_b"]
    assert reports[0].not_seen == ("Missed1", "Missed2", "Missed3")
    assert reports[1].seen == ("Seen1",)
    assert reports[1].not_seen == ("Missed4",)
    # 1 initial + 4 misses (1 each) + 1 seen (2) = 7 calls (not 1 + 5*2 = 11).
    assert snap_calls == 7


def test_format_report_filters_intentional_exclusions() -> None:
    custom_excluded = (
        ExcludedGroup(
            name="internal_ids",
            reason="internal identifiers",
            properties=frozenset({"Rsid"}),
            prefixes=("Grid",),
            suffixes=("GrabBag",),
        ),
    )
    rep = KindReport(
        kind="paragraph",
        seen=("ParaAdjust",),
        not_seen=("Rsid", "GridLines", "TableInteropGrabBag", "RealBlindSpot"),
        could_not_change=("BadProp",),
        not_tried=("ComplexStruct",),
    )

    assert unaccounted_not_seen(rep, custom_excluded) == ("RealBlindSpot",)
    text = format_report([rep], custom_excluded)
    assert "=== paragraph ===" in text
    assert "seen (1): ParaAdjust" in text
    assert "not seen (1 unaccounted, 3 excluded): RealBlindSpot" in text
    assert "Rsid" not in text
    assert "GridLines" not in text
    assert "TableInteropGrabBag" not in text
    assert "could not be changed (1): BadProp" in text
    assert "not tried (1): ComplexStruct" in text
    assert "unaccounted_not_seen=1 excluded=3" in text


def test_default_exclusion_groups_cover_named_omissions() -> None:
    for prop in (
        "Rsid",
        "ParRsid",
        "ParaHyphenationMaxHyphens",
        "CharFontFamily",
        "CharFontPitch",
        "GridMode",
        "ChartRowAsLabel",
        "ChartColumnAsLabel",
    ):
        assert excluded_reason(prop, EXCLUDED_GROUPS) is not None, prop
    assert excluded_reason("ParaBottomMargin", EXCLUDED_GROUPS) is None
