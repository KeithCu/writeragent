# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the app-agnostic blind-spot prober and report in :mod:`tests.edit_checks.blind_spots`."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from tests.edit_checks.blind_spots import (
    EXCLUDED_GROUPS,
    WRITER_BLIND_SPOT_KINDS,
    ExcludedGroup,
    KindReport,
    excluded_reason,
    format_report,
    main,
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
        sticky_write: set[str] | None = None,
        reject_restore: set[str] | None = None,
    ) -> None:
        self.values = dict(values)
        self._readonly = readonly or set()
        self._reject_write = reject_write or set()
        self._ignore_write = ignore_write or set()
        self._fail_read = fail_read or set()
        self._sticky_write = sticky_write or set()
        self._reject_restore = reject_restore or set()
        self._written_once: set[str] = set()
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
        if name in self._written_once:
            if name in self._reject_restore:
                raise ValueError(f"cannot restore {name}")
            if name in self._sticky_write:
                return
        self._written_once.add(name)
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


def test_probe_object_reuses_baseline_and_skips_resnapshot_on_miss() -> None:
    obj_a = _FakeUnoObj({"Missed1": 1, "Missed2": 2, "Missed3": 3})
    obj_b = _FakeUnoObj({"Seen1": 10, "Missed4": 4})
    snap_calls = 0

    def snap(_doc: Any) -> dict[str, Any]:
        nonlocal snap_calls
        snap_calls += 1
        return {"Seen1": obj_b.values["Seen1"]}

    rep_a, base = probe_object("kind_a", obj_a, None, snap)
    rep_b, _base = probe_object("kind_b", obj_b, None, snap, base_json=base)
    assert [rep_a.kind, rep_b.kind] == ["kind_a", "kind_b"]
    assert rep_a.not_seen == ("Missed1", "Missed2", "Missed3")
    assert rep_b.seen == ("Seen1",)
    assert rep_b.not_seen == ("Missed4",)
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
    assert "not restored (0): (none)" in text
    assert "unaccounted_not_seen=1 excluded=3" in text
    assert "not_restored=0" in text


def test_probe_object_records_not_restored_on_silent_and_raising_restore() -> None:
    obj = _FakeUnoObj(
        {"StickyProp": 10, "RaiseRestore": False, "CleanProp": 5},
        sticky_write={"StickyProp"},
        reject_restore={"RaiseRestore"},
    )
    report, _base = probe_object("sample", obj, None, lambda _d: {"CleanProp": obj.values["CleanProp"]})
    assert report.not_restored == ("RaiseRestore", "StickyProp")
    text = format_report([report], ())
    assert "not restored (2): RaiseRestore, StickyProp" in text
    assert "not_restored=2" in text


def test_main_rejects_unknown_kind_and_runs_one_runner_call_per_kind(capsys: Any) -> None:
    assert main(["--kind", "not_a_real_kind"]) == 2
    err = capsys.readouterr().err
    assert "not_a_real_kind" in err
    assert "page_style" in err

    mock_run = MagicMock(return_value=MagicMock(returncode=0))
    with patch("tests.edit_checks.blind_spots.subprocess.run", mock_run):
        assert main([]) == 0
    called_kinds = [call.kwargs["env"]["WRITERAGENT_BLIND_SPOTS_KINDS"] for call in mock_run.call_args_list]
    assert called_kinds == list(WRITER_BLIND_SPOT_KINDS)

    # A failure in one kind must not stop later kinds; main prints failed kinds and returns non-zero.
    results = [MagicMock(returncode=1), MagicMock(returncode=0), MagicMock(returncode=124)]
    mock_partial = MagicMock(side_effect=results)
    with patch("tests.edit_checks.blind_spots.subprocess.run", mock_partial):
        rc = main(["--kind", "table", "--kind", "row", "--kind", "cell"])
    assert rc != 0
    ran = [call.kwargs["env"]["WRITERAGENT_BLIND_SPOTS_KINDS"] for call in mock_partial.call_args_list]
    assert ran == ["table", "row", "cell"]
    err = capsys.readouterr().err
    assert "table" in err and "cell" in err and "row" not in err


def _str_literals(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Tuple):
        out: list[str] = []
        for el in node.elts:
            out.extend(_str_literals(el))
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _str_literals(node.left) + _str_literals(node.right)
    return []


def _roundtrip_property_tuples() -> dict[str, tuple[str, ...]]:
    """Extract every property-name tuple defined in ``tests/writer/roundtrip.py`` without importing UNO."""
    roundtrip_path = Path(__file__).resolve().parents[1] / "writer" / "roundtrip.py"
    tree = ast.parse(roundtrip_path.read_text(encoding="utf-8"))
    target_names = {"_CHAR", "_PARA_PLAIN", "_PARA_STATEFUL", "_CELL_BORDERS"}
    out: dict[str, tuple[str, ...]] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        name = node.targets[0].id
        if not (name in target_names or name.endswith("_PROPS")):
            continue
        names = tuple(_str_literals(node.value))
        if names:
            out[name] = names
    return out


def test_excluded_groups_do_not_overlap_roundtrip_property_tuples() -> None:
    # Object names (Name, TableName) are excluded on purpose because edit checks normalise object names away;
    # no other property read by roundtrip.py may be hidden by EXCLUDED_GROUPS.
    allowed_overlap = frozenset({"Name", "TableName"})
    tuples = _roundtrip_property_tuples()
    assert tuples, "expected property tuples in tests/writer/roundtrip.py"
    overlaps: list[str] = []
    for tuple_name, props in sorted(tuples.items()):
        for prop in props:
            if prop in allowed_overlap:
                continue
            reason = excluded_reason(prop, EXCLUDED_GROUPS)
            if reason is not None:
                overlaps.append(f"{tuple_name}.{prop} matched {reason}")
    assert overlaps == [], "excluded properties also read by roundtrip.py:\n" + "\n".join(overlaps)
