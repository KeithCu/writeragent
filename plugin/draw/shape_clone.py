# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shape cloning and picture reimport between documents or pages."""

from __future__ import annotations

import logging
import os
import tempfile
from typing import Any, NamedTuple

from plugin.doc.compound_undo import MISSING_PROP
from plugin.doc.text_helpers import iter_elements
from plugin.doc.visual_helpers import clear_complex_color
from plugin.framework.errors import best_effort, is_disposal
from plugin.framework.uno_context import create_property_value, get_service_manager
from plugin.framework.url_utils import path_to_file_url

log = logging.getLogger(__name__)


class ClonedShape(NamedTuple):
    shape: Any
    shape_type: str
    graphic_shapes: int  # this shape plus descendants
    graphic_reimports: int
    empty_group_message: str | None  # set, not raised


TEXT_CHAR_PROPS: tuple[str, ...] = (
    "CharHeight",
    "CharFontName",
    "CharWeight",
    "CharPosture",
    "CharColor",
    "CharUnderline",
    "CharStrikeout",
    "CharEscapement",
    "CharKerning",
    "CharLetterSpacing",
)

SHAPE_CLONE_PROPS: tuple[str, ...] = (
    "Name",
    "Visible",
    "ZOrder",
    "LayerID",
    "FillStyle",
    "FillColor",
    "FillTransparence",
    "LineStyle",
    "LineColor",
    "LineWidth",
    "LineTransparence",
    *TEXT_CHAR_PROPS,
    "TextAutoGrowHeight",
    "TextAutoGrowWidth",
    "TextHorizontalAdjust",
    "TextVerticalAdjust",
    "TextFitToSize",
    "CustomShapeGeometry",
    "Geometry",
    "Polygon",
    "PolyPolygon",
    "PolyPolygonBezier",
    "RotateAngle",
    "ParaAdjust",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaTopMargin",
    "ParaBottomMargin",
)

_FILL_STYLE_NAMES = {0: "none", 1: "solid", 2: "gradient", 3: "hatch", 4: "bitmap"}

FILL_STYLE_PROPS: dict[str, tuple[str, str | None]] = {
    "solid": ("FillColor", None),
    "gradient": ("FillGradient", "FillTransparenceGradient"),
    "hatch": ("FillHatch", None),
}


def fill_style_kind(val: Any) -> str:
    """Resolve FillStyle enum or int to standard kind name."""
    raw = getattr(val, "value", val)
    if isinstance(raw, str):
        raw_lower = raw.strip().lower()
        if raw_lower in _FILL_STYLE_NAMES.values():
            return raw_lower
        try:
            raw = int(raw)
        except ValueError:
            return "unknown"
    if isinstance(raw, int) and not isinstance(raw, bool):
        return _FILL_STYLE_NAMES.get(raw, "unknown")
    return "unknown"


def read_prop(obj: Any, name: str, default: Any = None) -> Any:
    """Read a UNO property via XPropertySet, falling back to attribute access.

    Re-raises disposal exceptions raw (unlike ``uno_read``, which wraps them in
    ``DocumentDisposedError``) because shape-clone callers and tests expect the
    original UNO disposal exception.
    """
    try:
        return obj.getPropertyValue(name)
    except Exception as exc:
        if is_disposal(exc):
            raise
    try:
        return getattr(obj, name)
    except Exception as exc:
        if is_disposal(exc):
            raise
        return default


def write_prop(obj: Any, name: str, value: Any) -> bool:
    """Write a UNO property via XPropertySet, falling back to attribute assignment."""
    try:
        obj.setPropertyValue(name, value)
        return True
    except Exception as exc:
        if is_disposal(exc):
            raise
    try:
        setattr(obj, name, value)
        return True
    except Exception as exc:
        if is_disposal(exc):
            raise
        return False


def copy_prop(dest: Any, src: Any, name: str) -> str:
    """Copy one UNO property or interface attribute.

    Returns "copied", "missing", or "rejected". Properties in XPropertySet
    use getPropertyValue/setPropertyValue; geometry falls back to getattr/setattr.
    """
    value = read_prop(src, name, MISSING_PROP)
    if value is MISSING_PROP:
        return "missing"
    if write_prop(dest, name, value):
        return "copied"
    if name in ("Position", "Size"):
        raise RuntimeError("Failed to set %s on cloned shape" % name)
    return "rejected"


def reimport_graphic(
    uno_ctx: Any,
    src_shape: Any,
    dest_shape: Any,
    *,
    image_path: str | None = None,
) -> bool:
    """Attach a graphic without sharing the Hidden source SfxItemPool (shared by design chrome and ppt_master)."""
    if uno_ctx is None:
        return False

    smgr = get_service_manager(uno_ctx)
    if smgr is None:
        return False
    provider = smgr.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", uno_ctx)
    if provider is None:
        return False

    # 1) Extracted image path — never opens the Hidden Graphic.
    if image_path and os.path.isfile(image_path):
        url = path_to_file_url(image_path)
        log.debug("clone graphic via extracted file path=%s", image_path)
        new_graphic = None
        try:
            new_graphic = provider.queryGraphic((create_property_value("URL", url),))
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("GraphicProvider.queryGraphic failed url=%s", url, exc_info=True)
        if new_graphic is not None and write_prop(dest_shape, "Graphic", new_graphic):
            return True

    # 2) Round-trip the live Graphic.
    graphic = read_prop(src_shape, "Graphic")
    if graphic is None:
        return False

    log.debug("clone graphic via storeGraphic fallback")
    for suffix, mime in ((".svg", "image/svg+xml"), (".png", "image/png")):
        fd, path = tempfile.mkstemp(suffix=suffix)
        try:
            os.close(fd)
            url = path_to_file_url(path)
            provider.storeGraphic(
                graphic,
                (
                    create_property_value("URL", url),
                    create_property_value("MimeType", mime),
                ),
            )
            new_graphic = provider.queryGraphic((create_property_value("URL", url),))
            if new_graphic is None or new_graphic is graphic:
                continue
            if write_prop(dest_shape, "Graphic", new_graphic):
                return True
        except Exception as exc:
            if is_disposal(exc):
                raise
            log.debug("graphic reimport %s failed", mime, exc_info=True)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    return False


_CLONE_COMPLEX_COLORS: dict[str, str] = {
    "FillColor": "FillComplexColor",
    "LineColor": "LineComplexColor",
    "CharColor": "CharComplexColor",
}


def _fill_clone(
    dest_doc: Any,
    clone: Any,
    src_shape: Any,
    shape_type: str,
    *,
    uno_ctx: Any,
    image_paths: list[str | None] | None,
    shape_index: int,
    warnings: list[str] | None,
) -> ClonedShape:
    """Copy *src_shape* onto *clone*, which is already in its container."""
    warn_start = len(warnings) if warnings is not None else 0

    def warn(token: str) -> None:
        if warnings is not None:
            warnings.append(token)

    for prop in SHAPE_CLONE_PROPS:
        res = copy_prop(clone, src_shape, prop)
        if res == "rejected":
            warn(f"rejected {prop} on shape {shape_index}")
        elif res == "copied" and prop in _CLONE_COMPLEX_COLORS:
            # The clone inherits the default drawing style's theme colour, which
            # .pptx export would write instead of the copied RGB.
            clear_complex_color(clone, _CLONE_COMPLEX_COLORS[prop])
        elif res == "copied" and prop == "FillStyle":
            fill_kind = fill_style_kind(read_prop(src_shape, "FillStyle"))
            # Solid needs nothing here because FillColor is already in SHAPE_CLONE_PROPS;
            # _clone_master_background has no such list and uses the "solid" row.
            if fill_kind not in ("none", "solid"):
                fill_spec = FILL_STYLE_PROPS.get(fill_kind)
                if fill_spec is None:
                    warn(f"fill {fill_kind} not copied on shape {shape_index}")
                else:
                    main_prop, extra_prop = fill_spec
                    if copy_prop(clone, src_shape, main_prop) != "copied":
                        warn(f"fill {fill_kind} not copied on shape {shape_index}")
                    elif extra_prop is not None:
                        copy_prop(clone, src_shape, extra_prop)

    graphic_shapes = 0
    graphic_reimports = 0
    if "GraphicObject" in shape_type:
        img_path = image_paths.pop(0) if image_paths else None
        reimported = reimport_graphic(
            uno_ctx,
            src_shape,
            clone,
            image_path=img_path,
        )
        graphic_shapes += 1
        if reimported:
            graphic_reimports += 1
        log.debug("clone graphic_reimport ok=%s type=%s", reimported, shape_type)

    if "GroupShape" in shape_type:
        try:
            src_child_count = int(src_shape.getCount())
        except Exception as exc:
            if is_disposal(exc):
                raise
            src_child_count = 0
        empty_group_message: str | None = None
        for child_idx in range(src_child_count):
            src_child = src_shape.getByIndex(child_idx)
            child_result = clone_shape(
                dest_doc,
                clone,
                src_child,
                uno_ctx=uno_ctx,
                image_paths=image_paths,
                shape_index=child_idx,
                warnings=warnings,
            )
            graphic_shapes += child_result.graphic_shapes
            graphic_reimports += child_result.graphic_reimports
            if child_result.empty_group_message is not None:
                empty_group_message = child_result.empty_group_message
                break
        if empty_group_message is None:
            try:
                dest_child_count = int(clone.getCount())
            except Exception as exc:
                if is_disposal(exc):
                    raise
                dest_child_count = 0
            if src_child_count > 0 and dest_child_count == 0:
                empty_group_message = (
                    f"Cloned group on shape {shape_index} has no children (expected {src_child_count})."
                )
        if empty_group_message is not None:
            return ClonedShape(
                shape=clone,
                shape_type=shape_type,
                graphic_shapes=graphic_shapes,
                graphic_reimports=graphic_reimports,
                empty_group_message=empty_group_message,
            )

    try:
        src_get_text: Any = getattr(src_shape, "getText", None)
        dst_get_text: Any = getattr(clone, "getText", None)
        if callable(src_get_text) and callable(dst_get_text):
            src_text: Any = src_get_text()
            dst_text: Any = dst_get_text()
            if src_text is not None and dst_text is not None:
                dst_text.setString(src_text.getString())
                for prop in TEXT_CHAR_PROPS:
                    if copy_prop(clone, src_shape, prop) == "copied" and prop == "CharColor":
                        clear_complex_color(clone, "CharComplexColor")
                src_portions: list[Any] = []
                if hasattr(src_text, "createEnumeration"):
                    src_portions = list(iter_elements(src_text.createEnumeration()))
                dst_portions: list[Any] = []
                if hasattr(dst_text, "createEnumeration"):
                    dst_portions = list(iter_elements(dst_text.createEnumeration()))
                fallback = src_portions[-1] if src_portions else None
                for idx, dst_portion in enumerate(dst_portions):
                    src_portion = src_portions[idx] if idx < len(src_portions) else fallback
                    if src_portion is not None:
                        for prop in TEXT_CHAR_PROPS:
                            if copy_prop(dst_portion, src_portion, prop) == "copied" and prop == "CharColor":
                                clear_complex_color(dst_portion, "CharComplexColor")
        else:
            res = copy_prop(clone, src_shape, "String")
            if res == "missing":
                get_str: Any = getattr(src_shape, "getString", None)
                set_str: Any = getattr(clone, "setString", None)
                if callable(get_str) and callable(set_str):
                    set_str(get_str())
    except Exception as exc:
        if is_disposal(exc):
            raise

    # Geometry last so layout or text properties do not overwrite shape metrics (shared with ppt_master).
    copy_prop(clone, src_shape, "Position")
    copy_prop(clone, src_shape, "Size")
    log.debug("clone_shape index=%s type=%s warnings=%s", shape_index, shape_type, warnings[warn_start:] if warnings is not None else [])
    return ClonedShape(
        shape=clone,
        shape_type=shape_type,
        graphic_shapes=graphic_shapes,
        graphic_reimports=graphic_reimports,
        empty_group_message=None,
    )


def clone_shape(
    dest_doc: Any,
    dest_container: Any,
    src_shape: Any,
    *,
    uno_ctx: Any = None,
    image_paths: list[str | None] | None = None,
    shape_index: int = 0,
    warnings: list[str] | None = None,
) -> ClonedShape:
    """Create a dest-owned shape, add it, then copy visual props + geometry.

    A clone that fails part way (other than by disposal) is removed from *dest_container* before the error propagates.
    """
    shape_type = getattr(src_shape, "ShapeType", "")
    if not (isinstance(shape_type, str) and shape_type):
        get_st = getattr(src_shape, "getShapeType", None)
        if callable(get_st):
            try:
                st_val = get_st()
                shape_type = str(st_val or "")
            except Exception as exc:
                if is_disposal(exc):
                    raise
                shape_type = ""
        else:
            shape_type = ""
    if not shape_type.startswith("com.sun.star."):
        raise RuntimeError("Unsupported shape type: %s" % shape_type)

    clone = dest_doc.createInstance(shape_type)
    if clone is None:
        raise RuntimeError(f"createInstance returned no shape for {shape_type}")

    dest_container.add(clone)
    try:
        return _fill_clone(
            dest_doc,
            clone,
            src_shape,
            shape_type,
            uno_ctx=uno_ctx,
            image_paths=image_paths,
            shape_index=shape_index,
            warnings=warnings,
        )
    except Exception as exc:
        # Skip cleanup when disposed (container is gone); best_effort keeps the original clone error on top.
        if not is_disposal(exc):
            best_effort(lambda: dest_container.remove(clone), "remove partial clone")
        raise
