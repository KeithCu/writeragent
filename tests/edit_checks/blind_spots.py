# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""App-agnostic snapshot blind-spot prober and Writer example suite.

For each ``(kind, uno_object)`` example provided by an app, :func:`probe_examples` iterates over
every writable property from ``getPropertySetInfo()``, mutates supported scalar values (numbers
get +350, booleans flip, strings change; everything else is listed as not tried), compares
snapshots as canonical JSON text, and restores the original value. Unnoticed changes restore the
original value without re-snapshotting, halving snapshot work.

Run on demand from the command line (never in CI)::

    WRITERAGENT_BLIND_SPOTS=1 .venv/bin/python -m plugin.testing_runner \\
        tests/edit_checks/test_edit_checks_uno.py test_blind_spots_report_uno
    .venv/bin/python -m tests.edit_checks.blind_spots
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

# com.sun.star.beans.PropertyAttribute.READONLY (udkapi/com/sun/star/beans/PropertyAttribute.idl:59).
_READONLY_ATTR = 16
# Track-changes toggles (never enable tracking) plus properties whose +350 probe value
# corrupts LibreOffice's internal table-line layout (cell.RowSpan=351 on a 2-row table
# aborts soffice on the next TableBorder2 read).
_NEVER_TOUCH = frozenset({"RecordChanges", "ShowChanges", "RowSpan"})
_NUMBER_DELTA = 350
WRITER_BLIND_SPOT_KINDS: tuple[str, ...] = (
    "paragraph",
    "words",
    "list_item",
    "table",
    "row",
    "cell",
    "page_style",
    "used_style",
    "unused_style",
    "frame",
    "shape",
    "picture",
    "section",
    "index",
    "footnote_settings",
)


@dataclass(frozen=True)
class ExcludedGroup:
    """One group of UNO properties intentionally omitted from snapshots, with a reason."""

    name: str
    reason: str
    properties: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()
    suffixes: tuple[str, ...] = ()

    def matches(self, prop_name: str) -> bool:
        if prop_name in self.properties:
            return True
        if self.prefixes and prop_name.startswith(self.prefixes):
            return True
        if self.suffixes and prop_name.endswith(self.suffixes):
            return True
        return False


# One list of property groups intentionally left out of snapshots, with a reason per group.
EXCLUDED_GROUPS: tuple[ExcludedGroup, ...] = (
    ExcludedGroup(
        name="rsid",
        reason="Word/LibreOffice internal revision-session ids that no reader sees and no tool writes",
        properties=frozenset({"Rsid", "ParRsid"}),
    ),
    ExcludedGroup(
        name="hyphenation",
        reason="Automatic hyphenation limits and tuning that no tool writes",
        properties=frozenset({"ParaIsHyphenation"}),
        prefixes=("ParaHyphenation",),
    ),
    ExcludedGroup(
        name="font_metadata",
        reason="Font family, pitch, charset, and style-name metadata derived from the font name rather than set directly",
        prefixes=("CharFontFamily", "CharFontPitch", "CharFontCharSet", "CharFontStyleName"),
    ),
    ExcludedGroup(
        name="asian_grid_and_register",
        reason="CJK text grid, register-true, and ruby-below layout settings that no tool writes",
        properties=frozenset({
            "StandardPageMode",
            "RubyBelow",
            "ParaRegisterModeActive",
            "ParaIsCharacterDistance",
            "ParaIsForbiddenRules",
            "ParaIsHangingPunctuation",
        }),
        prefixes=("Grid",),
    ),
    ExcludedGroup(
        name="table_chart_labels",
        reason="Chart-from-table label hints that no reader sees and no tool writes",
        properties=frozenset({"ChartRowAsLabel", "ChartColumnAsLabel"}),
    ),
    ExcludedGroup(
        name="interop_and_theme_internals",
        reason="Internal OOXML interop grab bags, complex-color theme slots, and user-defined XML attributes",
        properties=frozenset({"UserDefinedAttributes", "ParaUserDefinedAttributes"}),
        suffixes=("InteropGrabBag", "ComplexColor", "ColorTheme", "ColorLumMod", "ColorLumOff", "ColorTintOrShade"),
    ),
    ExcludedGroup(
        name="printer_and_display_hints",
        reason="Printer tray, print visibility, and UI display flags outside document content",
        properties=frozenset({
            "PrinterPaperTray",
            "PrinterPaperTrayIndex",
            "Print",
            "Printable",
            "Decorative",
            "Tooltip",
            "Hidden",
            "HasTextChangesOnly",
        }),
    ),
    ExcludedGroup(
        name="advanced_fill_and_bitmap",
        reason="Gradient, hatch, bitmap, and background-graphic fill tuning that no tool writes",
        prefixes=(
            "FillBitmap",
            "FillGradient",
            "FillHatch",
            "FillTransparenceGradient",
            "FillBackground",
            "FillColor2",
            "FillUseSlideBackground",
            "BackGraphic",
            "BackColorRGB",
            "BackColorTransparency",
            "BackgroundFullSize",
            "HeaderFill",
            "FooterFill",
            "HeaderBack",
            "FooterBack",
        ),
    ),
    ExcludedGroup(
        name="shadow_and_effects",
        reason="Drop shadows, glow, soft-edge, and text animation effects that no tool writes",
        prefixes=("Shadow", "GlowEffect", "GlowTextEffect", "SoftEdge", "TextAnimation"),
    ),
    ExcludedGroup(
        name="char_ornaments_and_kerning",
        reason="Rare character ornaments (overline, contour, relief, scale, optical sizing, auto-kerning) that no tool writes",
        properties=frozenset({
            "CharAutoKerning",
            "CharBackTransparent",
            "CharContoured",
            "CharCrossedOut",
            "CharFlash",
            "CharFontVariations",
            "CharNoHyphenation",
            "CharOpticalSizing",
            "CharOverline",
            "CharOverlineColor",
            "CharOverlineHasColor",
            "CharRelief",
            "CharRotation",
            "CharRotationIsFitToLine",
            "CharScaleWidth",
            "CharScriptHint",
            "CharTransparence",
            "CharCombineIsOn",
            "CharCombinePrefix",
            "CharCombineSuffix",
        }),
    ),
    ExcludedGroup(
        name="para_advanced_typography",
        reason="Advanced paragraph typography (composer, word/letter spacing bounds, auto-margins, chapter/line numbering, drop-cap options) that no tool writes",
        properties=frozenset({
            "ParaBackTransparent",
            "ParaChapterNumberingLevel",
            "ParaComposer",
            "ParaContextMargin",
            "ParaExpandSingleWord",
            "ParaFirstLineIndentRelative",
            "ParaIsAutoFirstLineIndent",
            "ParaIsConnectBorder",
            "ParaLastLineAdjust",
            "ParaLeftMarginRelative",
            "ParaLineNumberCount",
            "ParaLineNumberStartValue",
            "ParaRightMarginRelative",
            "ParaTopMarginRelative",
            "ParaBottomMarginRelative",
            "ParaTabStopDefaultDistance",
            "ParaVertAlignment",
            "DropCapWholeWord",
            "DropCapCharStyleName",
            "FontIndependentLineSpacing",
        }),
        prefixes=("ParaLetterSpacing", "ParaScaleWidth", "ParaWordSpacing"),
    ),
    ExcludedGroup(
        name="header_footer_and_collapsing_borders",
        reason="Collapsing border flag and header/footer border details that no tool writes",
        properties=frozenset({"CollapsingBorders"}),
        prefixes=("HeaderBorder", "HeaderTopBorder", "HeaderBottomBorder", "HeaderLeftBorder", "HeaderRightBorder", "HeaderShadow",
                  "FooterBorder", "FooterTopBorder", "FooterBottomBorder", "FooterLeftBorder", "FooterRightBorder", "FooterShadow"),
    ),
    ExcludedGroup(
        name="footnote_separator_line",
        reason="Page-style footnote separator line styling that no tool writes",
        prefixes=("FootnoteLine",),
    ),
    ExcludedGroup(
        name="frame_shape_layout_internals",
        reason="Low-level frame/shape geometry, chaining, contour, server map, text-box overflow, and relative-sizing switches",
        properties=frozenset({
            "AllowOverlap",
            "ChainName",
            "ChainNextName",
            "ChainPrevName",
            "ContourOutside",
            "CustomShapeData",
            "CustomShapeEngine",
            "FrameHeightAbsolute",
            "FrameHeightPercent",
            "FrameStyleName",
            "FrameWidthAbsolute",
            "FrameWidthPercent",
            "GraphicFilter",
            "GraphicIsInverted",
            "IsAutomaticContour",
            "IsPixelContour",
            "IsSyncHeightToWidth",
            "IsSyncWidthToHeight",
            "LayerID",
            "LayerName",
            "LineDashName",
            "LineEndCenter",
            "LineEndName",
            "LineEndWidth",
            "LineStartCenter",
            "LineStartName",
            "LineStartWidth",
            "PageToggle",
            "PositionLayoutDir",
            "RelativeHeight",
            "RelativeHeightRelation",
            "RelativeWidthRelation",
            "RowSpan",
            "ServerMap",
            "ShearAngle",
            "SurroundAnchorOnly",
            "SurroundContour",
            "TextBox",
            "TextChainNextName",
            "TextClipVerticalOverflow",
            "TextContourFrame",
            "TextLeftDistance",
            "TextLowerDistance",
            "TextMaximumFrameHeight",
            "TextMaximumFrameWidth",
            "TextMinimumFrameHeight",
            "TextMinimumFrameWidth",
            "TextRightDistance",
            "TextUpperDistance",
            "Transparency",
            "WidthType",
            "WrapInfluenceOnPosition",
            "WrapTextAtFlyStart",
            "WritingModeAutomatic",
            "RtlGutter",
            "Gamma",
            "AdjustBlue",
            "AdjustContrast",
            "AdjustGreen",
            "AdjustLuminance",
            "AdjustRed",
        }),
    ),
    ExcludedGroup(
        name="section_dde_and_per_section_notes",
        reason="DDE links and per-section footnote/endnote overrides that no tool writes",
        prefixes=("DDECommand", "FootnoteIs", "FootnoteNumbering", "FootnoteRestart", "EndnoteIs", "EndnoteNumbering", "EndnoteRestart"),
        properties=frozenset({"LinkRegion", "IsAutomaticUpdate"}),
    ),
    ExcludedGroup(
        name="index_internals",
        reason="Document index generation options and level style bindings outside the snapshot's index presence check",
        properties=frozenset({
            "CreateFromChapter",
            "CreateFromLevelParagraphStyles",
            "CreateFromMarks",
            "CreateFromOutline",
            "IsRelativeTabstops",
            "Level",
            "ParaStyleHeading",
            "ParaStyleLevel1",
            "ParaStyleLevel2",
            "ParaStyleLevel3",
            "ParaStyleLevel4",
            "ParaStyleLevel5",
            "ParaStyleLevel6",
            "ParaStyleLevel7",
            "ParaStyleLevel8",
            "ParaStyleLevel9",
            "ParaStyleLevel10",
            "ParaStyleSeparator",
            "TOCBookmark",
        }),
    ),
    ExcludedGroup(
        name="object_names",
        reason="Internal object names (TableName, Name) normalized out of edit-check snapshots",
        properties=frozenset({"Name", "TableName"}),
    ),
)


@dataclass(frozen=True)
class KindReport:
    """Blind-spot probe results for one kind of document object."""

    kind: str
    seen: tuple[str, ...]
    not_seen: tuple[str, ...]
    could_not_change: tuple[str, ...]
    not_tried: tuple[str, ...]
    not_restored: tuple[str, ...] = ()


def excluded_reason(prop_name: str, groups: Sequence[ExcludedGroup] = EXCLUDED_GROUPS) -> str | None:
    """Return the intentional-exclusion reason for *prop_name*, or ``None`` if not excluded."""
    for group in groups:
        if group.matches(prop_name):
            return f"{group.name}: {group.reason}"
    return None


def snapshot_json(snap: Any) -> str:
    """Canonical JSON text for comparing two snapshots."""
    return json.dumps(snap, sort_keys=True, default=repr)


def _mutated_value(value: Any) -> tuple[bool, Any]:
    """Return ``(can_try, new_value)`` for a scalar UNO property value."""
    if isinstance(value, bool):
        return True, not value
    if isinstance(value, (int, float)):
        return True, value + _NUMBER_DELTA
    if isinstance(value, str):
        return True, (f"{value}_probe" if value else "probe_value")
    return False, None


def probe_object(
    kind: str,
    obj: Any,
    doc: Any,
    snapshot_fn: Callable[[Any], Any],
    *,
    base_json: str | None = None,
) -> tuple[KindReport, str]:
    """Probe every writable property on *obj* and return ``(KindReport, latest_base_json)``.

    After a change that the snapshot did not notice, the old value is restored and probing
    continues without taking a fresh baseline snapshot, halving snapshot work.
    """
    base = snapshot_json(snapshot_fn(doc)) if base_json is None else base_json
    seen: list[str] = []
    not_seen: list[str] = []
    could_not_change: list[str] = []
    not_tried: list[str] = []
    not_restored: list[str] = []

    props = sorted(obj.getPropertySetInfo().getProperties(), key=lambda p: p.Name)
    for prop in props:
        name = prop.Name
        if prop.Attributes & _READONLY_ATTR:
            continue
        if name in _NEVER_TOUCH:
            not_tried.append(name)
            continue
        try:
            old = obj.getPropertyValue(name)
        except Exception:
            could_not_change.append(name)
            continue

        can_try, new = _mutated_value(old)
        if not can_try:
            not_tried.append(name)
            continue

        try:
            obj.setPropertyValue(name, new)
        except Exception:
            could_not_change.append(name)
            continue

        try:
            after_val = obj.getPropertyValue(name)
        except Exception:
            after_val = new
        if after_val == old:
            could_not_change.append(name)
            continue

        restored_ok = True
        try:
            after_json = snapshot_json(snapshot_fn(doc))
        finally:
            try:
                obj.setPropertyValue(name, old)
            except Exception:
                restored_ok = False
            else:
                try:
                    if obj.getPropertyValue(name) != old:
                        restored_ok = False
                except Exception:
                    restored_ok = False
        if not restored_ok:
            not_restored.append(name)

        if after_json != base:
            seen.append(name)
            base = snapshot_json(snapshot_fn(doc))
        else:
            not_seen.append(name)

    return (
        KindReport(
            kind=kind,
            seen=tuple(seen),
            not_seen=tuple(not_seen),
            could_not_change=tuple(could_not_change),
            not_tried=tuple(not_tried),
            not_restored=tuple(not_restored),
        ),
        base,
    )


def probe_examples(
    doc: Any,
    snapshot_fn: Callable[[Any], Any],
    examples: Sequence[tuple[str, Any]],
) -> list[KindReport]:
    """Probe every ``(kind, uno_object)`` example in *examples* against *snapshot_fn*."""
    base = snapshot_json(snapshot_fn(doc))
    reports: list[KindReport] = []
    for kind, obj in examples:
        report, base = probe_object(kind, obj, doc, snapshot_fn, base_json=base)
        reports.append(report)
    return reports


def unaccounted_not_seen(
    report: KindReport,
    excluded: Sequence[ExcludedGroup] = EXCLUDED_GROUPS,
) -> tuple[str, ...]:
    """Properties in ``report.not_seen`` that are neither seen nor listed in *excluded*."""
    return tuple(name for name in report.not_seen if excluded_reason(name, excluded) is None)


def format_report(
    reports: Sequence[KindReport],
    excluded: Sequence[ExcludedGroup] = EXCLUDED_GROUPS,
) -> str:
    """Format a human-readable blind-spot report showing only unaccounted ``not_seen`` properties."""
    lines: list[str] = []
    total_seen = 0
    total_unaccounted = 0
    total_excluded = 0
    total_unchangeable = 0
    total_not_tried = 0
    total_not_restored = 0

    for report in reports:
        unaccounted = unaccounted_not_seen(report, excluded)
        excl_count = len(report.not_seen) - len(unaccounted)
        total_seen += len(report.seen)
        total_unaccounted += len(unaccounted)
        total_excluded += excl_count
        total_unchangeable += len(report.could_not_change)
        total_not_tried += len(report.not_tried)
        total_not_restored += len(report.not_restored)

        lines.append(f"=== {report.kind} ===")
        lines.append(f"  seen ({len(report.seen)}): {', '.join(report.seen) or '(none)'}")
        lines.append(
            f"  not seen ({len(unaccounted)} unaccounted, {excl_count} excluded): "
            + (", ".join(unaccounted) or "(none)")
        )
        lines.append(
            f"  could not be changed ({len(report.could_not_change)}): "
            + (", ".join(report.could_not_change) or "(none)")
        )
        lines.append(f"  not tried ({len(report.not_tried)}): {', '.join(report.not_tried) or '(none)'}")
        lines.append(f"  not restored ({len(report.not_restored)}): {', '.join(report.not_restored) or '(none)'}")

    lines.append(
        f"TOTAL: seen={total_seen} unaccounted_not_seen={total_unaccounted} "
        f"excluded={total_excluded} could_not_change={total_unchangeable} "
        f"not_tried={total_not_tried} not_restored={total_not_restored}"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint that runs one ``plugin.testing_runner`` invocation per kind."""
    parser = argparse.ArgumentParser(description="Probe snapshot blind spots on a live LibreOffice document.")
    parser.add_argument(
        "--snapshot",
        choices=("writer", "raw"),
        default="writer",
        help="Snapshot function to probe: 'writer' (edit-checks adapter) or 'raw' (roundtrip.snapshot).",
    )
    parser.add_argument(
        "--kind",
        action="append",
        default=[],
        help="Limit probing to the named example kind(s); repeatable. Defaults to all 15 Writer kinds (one run each).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    kinds = tuple(args.kind) if args.kind else WRITER_BLIND_SPOT_KINDS
    unknown = sorted(set(kinds) - set(WRITER_BLIND_SPOT_KINDS))
    if unknown:
        print(
            f"Unknown blind-spot kind(s): {unknown}. Valid kinds: {list(WRITER_BLIND_SPOT_KINDS)}",
            file=sys.stderr,
        )
        return 2
    for kind in kinds:
        env = dict(os.environ)
        env["WRITERAGENT_BLIND_SPOTS"] = args.snapshot
        env["WRITERAGENT_BLIND_SPOTS_KINDS"] = kind
        proc = subprocess.run(
            [
                sys.executable,
                "-u",
                "-m",
                "plugin.testing_runner",
                "tests/edit_checks/test_edit_checks_uno.py",
                "test_blind_spots_report_uno",
            ],
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            return proc.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
