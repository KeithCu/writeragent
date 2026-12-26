# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Second reader for saved OOXML files (``.docx``, ``.xlsx``, ``.pptx``) without LibreOffice.

Checks for problems that LibreOffice's own reload hides — such as a ``.docx`` run carrying
both ``w:themeColor="accent1"`` and a conflicting ``w:val="CC3300"`` (LibreOffice reads
``w:val``, whereas Word goes by ``w:themeColor``) — as well as broken internal package
relationships, duplicate WordprocessingML IDs, unparseable XML, and ``python-docx`` /
``openpyxl`` load errors.
"""

from __future__ import annotations

import colorsys
import json
import os
import posixpath
import re
import subprocess
import sys
import warnings
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote

_docx: Any
try:
    import docx as _docx
except ImportError:
    # System LO_PYTHON on Ubuntu CI does not include .venv dev packages.
    _docx = None

_openpyxl: Any
try:
    import openpyxl as _openpyxl
except ImportError:
    _openpyxl = None

# Names an interpreter that does have the two libraries, for a caller that does not.
LIBRARY_PYTHON_ENV = "WRITERAGENT_EDIT_CHECKS_LIBRARY_PYTHON"

_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

_HEX6_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
_HEX2_RE = re.compile(r"^[0-9A-Fa-f]{2}$")

# Per-channel RGB tolerance absorbing 8-bit themeTint/themeShade and HSL round-trip rounding.
_COLOR_TOLERANCE = 5

# Default WordprocessingML ST_ThemeColor -> DrawingML a:clrScheme child name mapping
# (ECMA-376 Part 1 §17.18.97, §17.15.1.20).
_DEFAULT_THEME_ALIASES: dict[str, str] = {
    "dark1": "dk1",
    "dk1": "dk1",
    "text1": "dk1",
    "tx1": "dk1",
    "light1": "lt1",
    "lt1": "lt1",
    "background1": "lt1",
    "bg1": "lt1",
    "dark2": "dk2",
    "dk2": "dk2",
    "text2": "dk2",
    "tx2": "dk2",
    "light2": "lt2",
    "lt2": "lt2",
    "background2": "lt2",
    "bg2": "lt2",
    "accent1": "accent1",
    "accent2": "accent2",
    "accent3": "accent3",
    "accent4": "accent4",
    "accent5": "accent5",
    "accent6": "accent6",
    "hyperlink": "hlink",
    "hlink": "hlink",
    "followedHyperlink": "folHlink",
    "folHlink": "folHlink",
}

_CLR_SCHEME_MAPPING_ATTRS: dict[str, tuple[str, ...]] = {
    "bg1": ("background1", "bg1"),
    "t1": ("text1", "tx1"),
    "bg2": ("background2", "bg2"),
    "t2": ("text2", "tx2"),
    "accent1": ("accent1",),
    "accent2": ("accent2",),
    "accent3": ("accent3",),
    "accent4": ("accent4",),
    "accent5": ("accent5",),
    "accent6": ("accent6",),
    "hyperlink": ("hyperlink", "hlink"),
    "followedHyperlink": ("followedHyperlink", "folHlink"),
}

_DUPLICATE_ID_TAGS: dict[str, str] = {
    f"{{{_W_NS}}}bookmarkStart": "bookmarkStart",
    f"{{{_W_NS}}}comment": "comment",
    f"{{{_W_NS}}}footnote": "footnote",
}


def _parse_hex_rgb(value: str | None) -> tuple[int, int, int] | None:
    if value is None or not _HEX6_RE.match(value):
        return None
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def _apply_tint_or_shade(
    rgb: tuple[int, int, int],
    *,
    tint_hex: str | None,
    shade_hex: str | None,
) -> tuple[int, int, int]:
    """Apply OOXML ``w:themeTint`` or ``w:themeShade`` (00..FF) to HSL luminance (ECMA-376 §17.3.2.6)."""
    if tint_hex is None and shade_hex is None:
        return rgb
    h, lum, s = colorsys.rgb_to_hls(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
    if tint_hex is not None and _HEX2_RE.match(tint_hex):
        factor = int(tint_hex, 16) / 255.0
        lum = lum * factor + (1.0 - factor)
    elif shade_hex is not None and _HEX2_RE.match(shade_hex):
        factor = int(shade_hex, 16) / 255.0
        lum = lum * factor
    r, g, b = colorsys.hls_to_rgb(h, max(0.0, min(1.0, lum)), s)
    return (round(r * 255.0), round(g * 255.0), round(b * 255.0))


def _read_docx_theme_palette(parsed: dict[str, ET.Element]) -> dict[str, tuple[int, int, int]]:
    """Map WordprocessingML ``ST_ThemeColor`` names to RGB tuples from ``word/theme/theme1.xml``."""
    theme_root = parsed.get("word/theme/theme1.xml")
    if theme_root is None:
        return {}
    clr_scheme = theme_root.find(f".//{{{_A_NS}}}clrScheme")
    if clr_scheme is None:
        return {}

    slots: dict[str, tuple[int, int, int]] = {}
    for child in clr_scheme:
        slot = child.tag.rsplit("}", 1)[-1]
        srgb = child.find(f"{{{_A_NS}}}srgbClr")
        if srgb is not None:
            rgb = _parse_hex_rgb(srgb.attrib.get("val"))
            if rgb is not None:
                slots[slot] = rgb
                continue
        sys_clr = child.find(f"{{{_A_NS}}}sysClr")
        if sys_clr is not None:
            rgb = _parse_hex_rgb(sys_clr.attrib.get("lastClr"))
            if rgb is not None:
                slots[slot] = rgb

    aliases = dict(_DEFAULT_THEME_ALIASES)
    settings_root = parsed.get("word/settings.xml")
    if settings_root is not None:
        mapping = settings_root.find(f".//{{{_W_NS}}}clrSchemeMapping")
        if mapping is not None:
            for attr, names in _CLR_SCHEME_MAPPING_ATTRS.items():
                mapped = mapping.attrib.get(f"{{{_W_NS}}}{attr}")
                if mapped and mapped in _DEFAULT_THEME_ALIASES:
                    target_slot = _DEFAULT_THEME_ALIASES[mapped]
                    for alias in names:
                        aliases[alias] = target_slot

    return {name: slots[slot] for name, slot in aliases.items() if slot in slots}


def _rels_base_dir(rels_name: str) -> str:
    if rels_name == "_rels/.rels" or rels_name.startswith("_rels/"):
        return ""
    if "/_rels/" in rels_name:
        return rels_name.rsplit("/_rels/", 1)[0]
    return posixpath.dirname(rels_name)


def _part_rels_path(part_name: str) -> str:
    dirname, basename = posixpath.split(part_name)
    return f"{dirname}/_rels/{basename}.rels" if dirname else f"_rels/{basename}.rels"


def _check_relationships(
    archive_names: set[str],
    parsed: dict[str, ET.Element],
    problems: list[str],
) -> None:
    rels_by_path: dict[str, set[str]] = {}
    for name, root in parsed.items():
        if not name.lower().endswith(".rels"):
            continue
        ids: set[str] = set()
        rels_by_path[name] = ids
        base_dir = _rels_base_dir(name)
        for elem in root.iter():
            if elem.tag != f"{{{_RELS_NS}}}Relationship":
                continue
            rid = elem.attrib.get("Id", "")
            if rid:
                ids.add(rid)
            if elem.attrib.get("TargetMode", "").lower() == "external":
                continue
            target = elem.attrib.get("Target", "")
            target_path = target.split("#", 1)[0]
            if not target_path:
                if not target.startswith("#"):
                    problems.append(f"missing target in {name}: {rid} -> {target!r}")
                continue
            if target_path.startswith("/"):
                resolved = posixpath.normpath(target_path.lstrip("/"))
            elif base_dir:
                resolved = posixpath.normpath(posixpath.join(base_dir, target_path))
            else:
                resolved = posixpath.normpath(target_path)
            if resolved not in archive_names and unquote(resolved) not in archive_names:
                problems.append(f"missing target in {name}: {rid} -> {target}")

    rel_prefix = f"{{{_OFFICE_REL_NS}}}"
    for part_name, root in parsed.items():
        if part_name.lower().endswith(".rels"):
            continue
        rels_path = _part_rels_path(part_name)
        known_ids = rels_by_path.get(rels_path, set())
        for elem in root.iter():
            for attr_name, attr_val in elem.attrib.items():
                if attr_name.startswith(rel_prefix) and attr_val and attr_val not in known_ids:
                    problems.append(f"missing relationship in {part_name}: {attr_val} not in {rels_path}")


def _check_docx_color_attr(
    part_name: str,
    elem_name: str,
    attrib: dict[str, str],
    palette: dict[str, tuple[int, int, int]],
    *,
    theme_attr: str,
    tint_attr: str,
    shade_attr: str,
    val_attr: str,
    problems: list[str],
) -> None:
    theme_name = attrib.get(f"{{{_W_NS}}}{theme_attr}")
    if not theme_name or theme_name == "none" or not palette:
        return
    plain_hex = attrib.get(f"{{{_W_NS}}}{val_attr}")
    actual_rgb = _parse_hex_rgb(plain_hex)
    if actual_rgb is None:
        return
    base_rgb = palette.get(theme_name)
    if base_rgb is None:
        problems.append(f"unknown theme color in {part_name}: w:{elem_name} {theme_attr}={theme_name!r}")
        return
    expected_rgb = _apply_tint_or_shade(
        base_rgb,
        tint_hex=attrib.get(f"{{{_W_NS}}}{tint_attr}"),
        shade_hex=attrib.get(f"{{{_W_NS}}}{shade_attr}"),
    )
    if max(abs(e - a) for e, a in zip(expected_rgb, actual_rgb)) > _COLOR_TOLERANCE:
        assert plain_hex is not None
        er, eg, eb = expected_rgb
        problems.append(
            f"theme color disagrees in {part_name}: w:{elem_name} "
            f"{theme_attr}={theme_name!r} expects #{er:02X}{eg:02X}{eb:02X}, got #{plain_hex.upper()}"
        )


def _check_docx_parts(parsed: dict[str, ET.Element], problems: list[str]) -> None:
    palette = _read_docx_theme_palette(parsed)
    w_color_tag = f"{{{_W_NS}}}color"
    w_shd_tag = f"{{{_W_NS}}}shd"
    w_u_tag = f"{{{_W_NS}}}u"
    w_id_attr = f"{{{_W_NS}}}id"

    for part_name, root in parsed.items():
        if not part_name.startswith("word/") or part_name.lower().endswith(".rels"):
            continue
        seen_ids: dict[str, set[str]] = {kind: set() for kind in _DUPLICATE_ID_TAGS.values()}
        for elem in root.iter():
            tag = elem.tag
            if tag == w_color_tag:
                _check_docx_color_attr(
                    part_name,
                    "color",
                    elem.attrib,
                    palette,
                    theme_attr="themeColor",
                    tint_attr="themeTint",
                    shade_attr="themeShade",
                    val_attr="val",
                    problems=problems,
                )
            elif tag == w_u_tag:
                _check_docx_color_attr(
                    part_name,
                    "u",
                    elem.attrib,
                    palette,
                    theme_attr="themeColor",
                    tint_attr="themeTint",
                    shade_attr="themeShade",
                    val_attr="color",
                    problems=problems,
                )
            elif tag == w_shd_tag:
                _check_docx_color_attr(
                    part_name,
                    "shd",
                    elem.attrib,
                    palette,
                    theme_attr="themeColor",
                    tint_attr="themeTint",
                    shade_attr="themeShade",
                    val_attr="color",
                    problems=problems,
                )
                _check_docx_color_attr(
                    part_name,
                    "shd",
                    elem.attrib,
                    palette,
                    theme_attr="themeFill",
                    tint_attr="themeFillTint",
                    shade_attr="themeFillShade",
                    val_attr="fill",
                    problems=problems,
                )
            kind = _DUPLICATE_ID_TAGS.get(tag)
            if kind is not None:
                wid = elem.attrib.get(w_id_attr)
                if wid is not None:
                    if wid in seen_ids[kind]:
                        problems.append(f"duplicate {kind} w:id={wid!r} in {part_name}")
                    else:
                        seen_ids[kind].add(wid)


def _check_with_library(file_path: Path, ext: str, problems: list[str]) -> None:
    """Add a problem when ``python-docx`` or ``openpyxl`` cannot open the saved file.

    LibreOffice's own Python often has neither library; the check then runs in the
    interpreter named by ``LIBRARY_PYTHON_ENV``.
    """
    if ext == ".docx":
        library, name = _docx, "python-docx"
    elif ext == ".xlsx":
        library, name = _openpyxl, "openpyxl"
    else:
        return
    if library is None:
        python = os.environ.get(LIBRARY_PYTHON_ENV)
        if python:
            # -I: the saved file's folder and PYTHON* variables of soffice stay out of the import path.
            # The child must not hand off again: if it lacks the library too, it would
            # start itself without end.
            env = {key: value for key, value in os.environ.items() if key != LIBRARY_PYTHON_ENV}
            done = subprocess.run(
                [python, "-I", __file__, str(file_path)],
                capture_output=True,
                text=True,
                check=True,
                timeout=300,
                env=env,
            )
            problems.extend(json.loads(done.stdout))
        return
    try:
        if ext == ".docx":
            library.Document(str(file_path))
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                library.load_workbook(file_path).close()
    except Exception as exc:
        # python-docx puts the path in some errors (docx/api.py Document);
        # the same package saved under two names must still compare equal.
        detail = str(exc).replace(str(file_path), "the file")
        problems.append(f"{name} failed to open the file: {type(exc).__name__}: {detail}")


def check_saved_file(path: str | os.PathLike[str]) -> list[str]:
    """Inspect a saved ``.docx``, ``.xlsx``, or ``.pptx`` archive without LibreOffice and return any problems."""
    file_path = Path(path)
    ext = file_path.suffix.lower()
    problems: list[str] = []

    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            names = zf.namelist()
            archive_names = set(names)
            parsed: dict[str, ET.Element] = {}
            for name in names:
                if not name.lower().endswith((".xml", ".rels")):
                    continue
                try:
                    parsed[name] = ET.fromstring(zf.read(name))
                except ET.ParseError as exc:
                    problems.append(f"unparseable XML in {name}: {exc}")
    except (zipfile.BadZipFile, OSError) as exc:
        return [f"bad zip archive: {exc}"]

    _check_relationships(archive_names, parsed, problems)
    if ext == ".docx":
        _check_docx_parts(parsed, problems)
    _check_with_library(file_path, ext, problems)
    return problems


def new_file_problems(before: Sequence[str], after: Sequence[str]) -> list[str]:
    """Return only problems in *after* that were not already present in *before* (preserving multiplicity)."""
    remaining = Counter(before)
    out: list[str] = []
    for item in after:
        if remaining[item] > 0:
            remaining[item] -= 1
        else:
            out.append(item)
    return out


if __name__ == "__main__":
    # Run by _check_with_library in an interpreter that has the libraries.
    found: list[str] = []
    _check_with_library(Path(sys.argv[1]), Path(sys.argv[1]).suffix.lower(), found)
    print(json.dumps(found))
