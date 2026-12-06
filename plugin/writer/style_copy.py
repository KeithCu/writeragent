# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Helpers for making a new style: copy another style's direct properties, and keep the new style's proxy alive."""

from __future__ import annotations

from collections import deque
import logging
from typing import Any

from plugin.doc.text_helpers import PROPERTY_READONLY
from plugin.framework.errors import reraise_if_disposed

log = logging.getLogger("writeragent.writer")

_STYLE_KEEPALIVE: deque[Any] = deque(maxlen=256)


def keep_style_alive(style: Any) -> None:
    """Hold a reference to *style* so SwXStyle destructor does not race SwXStyleFamily FindStyle.

    The last Python ref sends a oneway URP release. The destructor blocks on
    the SolarMutex at refcount 0. A concurrent or subsequent getByName that
    holds the mutex queryInterfaces that dying listener, and soffice aborts.
    Keeping proxies alive in a bounded deque ensures destruction never overlaps lookup.
    """
    if style is not None:
        _STYLE_KEEPALIVE.append(style)


# Metadata, plus read-only diffs that fail or change value when copied.
# FollowStyle is not in the direct-value walk: paragraph clones set it explicitly
# (even when inherited), and a new page style's FollowStyle must stay itself
# (copying the source's would chain the clone into the source's next style).
_CLONE_SKIP_PROPS = frozenset({
    "Name", "DisplayName", "IsPhysical", "IsUserDefined", "Category",
    "ParentStyle", "FollowStyle", "IsInUse", "UserDefinedAttributes",
    "CharDiffHeight", "CharDiffHeightAsian", "CharDiffHeightComplex",
    # Header/footer XText is read-only (PropertyAttribute.READONLY, attrs 17)
    # and must not be assigned onto the clone. Listing the names here keeps
    # that true if a future LibreOffice drops READONLY. Flow is copied by
    # page._copy_page_regions, not by setPropertyValue. No TypeClass.INTERFACE
    # filter: this walk also clones paragraph and character styles.
    "HeaderText", "HeaderTextLeft", "HeaderTextRight", "HeaderTextFirst",
    "FooterText", "FooterTextLeft", "FooterTextRight", "FooterTextFirst",
})


def copy_direct_style_properties(source: Any, dest: Any) -> tuple[list[str], list[str]]:
    """Copy DIRECT_VALUE properties. Inherited defaults stay inherited.

    Returns (copied names, names that were direct but could not be set).
    """
    try:
        props = source.getPropertySetInfo().getProperties()
    except Exception as e:
        reraise_if_disposed(e)
        raise RuntimeError("Could not read style properties: %s" % e) from e
    copied: list[str] = []
    skipped: list[str] = []
    for prop in props:
        name = prop.Name
        if name in _CLONE_SKIP_PROPS or prop.Attributes & PROPERTY_READONLY:
            continue
        try:
            state = source.getPropertyState(name)
        except Exception as exc:
            reraise_if_disposed(exc)
            skipped.append(name)
            continue
        if state.value != "DIRECT_VALUE":
            continue
        try:
            dest.setPropertyValue(name, source.getPropertyValue(name))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.warning("style clone: could not copy property %s", name, exc_info=True)
            skipped.append(name)
            continue
        copied.append(name)
    return copied, skipped
