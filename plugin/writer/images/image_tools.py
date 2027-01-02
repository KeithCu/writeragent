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
"""Image insertion and gallery helpers for LibreOffice."""

import base64
import hashlib
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import TYPE_CHECKING, Any, Iterable, cast
import uno
from com.sun.star.awt import Size
from com.sun.star.beans import PropertyValue
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER, AT_FRAME
from plugin.calc.calc_utils import anchor_shape_at_cell, selection_top_left_cell
from plugin.doc import visual_helpers
from plugin.doc.compound_undo import UndoLock, WriterCompoundUndo, add_shape_insert_undo, edit_with_property_undo
from plugin.doc.text_helpers import KeepViewSelection, clone_text_range
from plugin.framework.errors import ToolExecutionError, best_effort, is_disposal, uno_read
from plugin.framework.i18n import _
from plugin.framework.uno_context import execute_dispatch, get_ctx, uno_any, uno_same
from plugin.writer.images import image_mark
from plugin.writer.record_changes import insert_recorded_content, is_recording_changes, record_changes

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

GALLERY_NAME = "writeragent_images"
# com.sun.star.graphic.GraphicType.EMPTY: a picture whose data was not loaded.
GRAPHIC_EMPTY = 0
# JPEG fallback quality passed as FilterData Quality: 85 leaves less compression noise
# around small text than LibreOffice's default of 75 (JpegWriter.cxx:124) and stays far
# smaller than PNG.
JPEG_EXPORT_QUALITY = 85
_STREAM_READ_CHUNK_BYTES = 65536


def image_cache_dir() -> str:
    """Cache for downloaded images; under the temp dir, so should_link treats it as embed-only."""
    return os.path.join(tempfile.gettempdir(), "writeragent_images")


def _path_under_dir(path: str, directory: str) -> bool:
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(directory)]) == os.path.realpath(directory)
    except (ValueError, OSError):
        return False


def _should_link_image_path(img_path: str) -> bool:
    """True for a user's own file, which Writer keeps as a link; temp/cache/generated paths are embedded."""
    return bool(img_path) and os.path.isfile(img_path) and not _path_under_dir(os.path.abspath(img_path), tempfile.gettempdir())


def _file_url_for_path(img_path: str) -> str:
    return uno.systemPathToFileUrl(os.path.abspath(img_path))


def _apply_graphic_properties(graphic: Any, *, width: int | None = None, height: int | None = None, title: str, description: str, anchor_type: Any = AS_CHARACTER) -> None:
    # Never use hasattr(graphic, "PropName") — PyUNO raises UnknownPropertyException.
    if anchor_type is not None:
        visual_helpers.safe_set_property(graphic, "AnchorType", anchor_type)
    if width is not None and height is not None:
        size = Size(width, height)
        if visual_helpers.has_uno_property(graphic, "Width") and visual_helpers.has_uno_property(graphic, "Height"):
            visual_helpers.safe_set_property(graphic, "Width", width)
            visual_helpers.safe_set_property(graphic, "Height", height)
        elif not visual_helpers.safe_set_property(graphic, "Size", size):
            if not visual_helpers.safe_try_method(graphic, "setSize", size):
                log.debug("_apply_graphic_properties: could not set size %dx%d", width, height)
    if title:
        visual_helpers.safe_set_property(graphic, "Title", title)
    if description:
        visual_helpers.safe_set_property(graphic, "Description", description)


def _graphic_from_provider(ctx: Any, file_url: str) -> Any | None:
    try:
        smgr = ctx.ServiceManager
        gp = smgr.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
        if gp is None:
            return None
        props = (PropertyValue(Name="URL", Value=file_url),)
        return gp.queryGraphic(props)
    except Exception as ex:
        log.debug("_graphic_from_provider failed: %s", ex)
        return None


def _require_decodable_image(ctx: Any | None, img_path: str) -> None:
    """Raise when GraphicProvider cannot decode *img_path*.

    Setting GraphicURL on a Writer picture accepts a missing or undecodable
    file and still inserts an empty graphic (``SwXFrame`` GraphicURL,
    ``sw/source/core/unocore/unoframe.cxx:2822-2827``).
    ``GraphicProvider.queryGraphic`` returns no graphic then
    (``vcl/source/graphic/UnoGraphicProvider.cxx:306``). Checking first keeps
    a header/footer insert from turning the region on, which empties undo.
    """
    load_ctx = ctx if ctx is not None else get_ctx()
    xgraphic = _graphic_from_provider(load_ctx, _file_url_for_path(img_path))
    if xgraphic is None or xgraphic.GraphicType == GRAPHIC_EMPTY:
        raise RuntimeError("Could not load image: %s" % img_path)


def graphic_from_bytes(ctx: Any, data: bytes) -> Any:
    """Decode raw image bytes into an XGraphic via GraphicProvider."""
    smgr = ctx.ServiceManager
    stream = smgr.createInstanceWithArgumentsAndContext(
        "com.sun.star.io.SequenceInputStream",
        (uno.ByteSequence(data),),
        ctx,
    )
    gp = smgr.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
    graphic = gp.queryGraphic((PropertyValue(Name="InputStream", Value=stream),)) if gp is not None else None
    if graphic is None:
        raise ToolExecutionError(_("Could not decode the preview image."), code="VISION_ERROR")
    return graphic


def graphic_pixel_size_from_path(ctx: Any, image_path: str) -> tuple[int | None, int | None]:
    # Probe reads pixel size (or vector fallback). The probed XGraphic is not reused
    # for insertion because _create_embedded_graphic prefers GraphicURL and keeps Graphic
    # only as a fallback.
    try:
        file_url = _file_url_for_path(image_path)
        xgraphic = _graphic_from_provider(ctx, file_url)
        if xgraphic is not None:
            return visual_helpers.graphic_pixel_size(xgraphic)
    except Exception as ex:
        log.debug("graphic_pixel_size_from_path failed: %s", ex)
    return None, None


def _is_same_graphic(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    if a is b or a == b:
        return True
    a_name = a.getName()
    b_name = b.getName()
    if a_name and a_name == b_name:
        return True
    return False


# After .uno:InsertGraphic, verify the selection is a new graphic so a silent
# dispatch failure cannot resize or replace an unrelated selected object.
def _dispatch_insert_linked_graphic(ctx: Any, model: Any, file_url: str) -> Any | None:
    """Insert a linked image via .uno:InsertGraphic (LO 6.1+).

    Setting GraphicURL directly embeds bytes; AsLink keeps the ODT small.
    """
    try:
        before = visual_helpers.selected_graphic_object(model)
        props = (
            PropertyValue(Name="FileName", Value=file_url),
            PropertyValue(Name="AsLink", Value=True),
        )
        execute_dispatch(ctx, model.getCurrentController(), ".uno:InsertGraphic", props)
        after = visual_helpers.selected_graphic_object(model)
        if after is not None and not _is_same_graphic(before, after):
            return after
        log.debug("_dispatch_insert_linked_graphic: selection unchanged")
        return None
    except Exception:
        log.debug("_dispatch_insert_linked_graphic failed", exc_info=True)
        return None


def _assign_graphic_source(graphic: Any, file_url: str, ctx: Any | None = None) -> bool:
    if visual_helpers.safe_set_property(graphic, "GraphicURL", file_url):
        return True
    xgraphic = _graphic_from_provider(ctx, file_url)
    if xgraphic is not None and visual_helpers.safe_set_property(graphic, "Graphic", xgraphic):
        return True
    return False


def _create_embedded_graphic(model: Any, inside: str, file_url: str, ctx: Any | None = None) -> Any:
    if visual_helpers.is_writer_like(inside):
        graphic = model.createInstance(visual_helpers.WRITER_GRAPHIC_SERVICE)
    else:
        graphic = model.createInstance(visual_helpers.DRAW_GRAPHIC_SERVICE)
    if graphic is None:
        raise RuntimeError(f"Failed to create graphic instance for {inside}")
    if _assign_graphic_source(graphic, file_url, ctx=ctx):
        return graphic
    raise RuntimeError("Could not assign GraphicURL or Graphic to embedded graphic")


def _dispatch_insert_image(
    ctx: Any,
    model: Any,
    img_path: str,
    width_units: int,
    height_units: int,
    title: str = "",
    description: str = "",
    *,
    text_cursor: Any = None,
    add_frame: bool = False,
    page_index: int | None = None,
    x_mm: int | float | None = None,
    y_mm: int | float | None = None,
) -> Any:
    inside = visual_helpers.get_visual_doc_type(model)
    with WriterCompoundUndo(model, _("WriterAgent: Insert image")):
        if visual_helpers.is_writer_like(inside):
            if add_frame:
                _insert_frame(
                    ctx, model, img_path, width_units, height_units, title, description,
                    text_cursor=text_cursor,
                )
                return None
            return _insert_writer_graphic(
                ctx,
                model,
                img_path,
                width_units,
                height_units,
                title,
                description,
                text_cursor=text_cursor,
            )
        if add_frame:
            log.debug("insert_image: add_frame is Writer/Web only; ignoring on %s", inside)
        return _insert_image_to_drawpage(
            ctx,
            model,
            inside,
            img_path,
            width_units,
            height_units,
            title,
            description,
            page_index=page_index,
            x_mm=x_mm,
            y_mm=y_mm,
        )


def insert_image(
    ctx: Any,
    model: Any,
    img_path: str,
    width_px: int,
    height_px: int,
    title: str = "",
    description: str = "",
    add_to_gallery: bool = True,
    add_frame: bool = False,
    *,
    size_units: tuple[int, int] | None = None,
    text_cursor: Any = None,
) -> None:
    """Inserts an image into the document.

    width_px, height_px: Source/generate pixels, not on-page millimetres.
    Display size is capped (``px_to_display_units``) so a 1024px generate
    stays a ~135mm inset instead of filling the Writer page.
    size_units overrides the pixel conversion when the frame size is already known.
    add_frame is Writer/Web only.
    """
    if size_units is not None:
        width_units, height_units = size_units
    else:
        width_units, height_units = visual_helpers.px_to_display_units(width_px, height_px)

    # Gallery is filesystem-only; keep it outside the document undo group.
    _dispatch_insert_image(
        ctx,
        model,
        img_path,
        width_units,
        height_units,
        title,
        description,
        text_cursor=text_cursor,
        add_frame=add_frame,
    )

    if add_to_gallery:
        add_image_to_gallery(ctx, img_path)


def insert_embedded_image(
    doc: Any,
    img_path: str,
    *,
    width_units: int,
    height_units: int,
    title: str = "",
    description: str = "",
    ctx: Any | None = None,
) -> Any:
    """Create an AS_CHARACTER embedded graphic from a local file path."""
    graphic = _create_embedded_graphic(doc, "writer", _file_url_for_path(img_path), ctx=ctx)
    _apply_graphic_properties(
        graphic,
        width=width_units,
        height=height_units,
        title=title,
        description=description,
        anchor_type=AS_CHARACTER,
    )
    return graphic


def insert_image_at_locator(ctx: Any, model: Any, img_path: str, width_mm: int | float = 80, height_mm: int | float = 80, title: str = "", description: str = "", text_cursor: Any = None, page_index: int | None = None, x_mm: int | float | None = None, y_mm: int | float | None = None) -> Any:
    """Insert at an optional Writer text cursor, or current view cursor / draw page.

    width_mm, height_mm: display size in millimetres.
    For Draw/Impress, optional page_index (0-based) and x_mm/y_mm; omitted x/y centers on the page.
    Returns the inserted graphic object. Insert failures raise.
    """
    width_units, height_units = visual_helpers.mm_to_units(width_mm, height_mm)
    return _dispatch_insert_image(
        ctx,
        model,
        img_path,
        width_units,
        height_units,
        title,
        description,
        text_cursor=text_cursor,
        page_index=page_index,
        x_mm=x_mm,
        y_mm=y_mm,
    )


def insert_image_into_header_footer(
    model: Any,
    img_path: str,
    region: str,
    *,
    width_mm: int | float = 80,
    height_mm: int | float = 80,
    style_name: str | None = None,
    auto_height: bool = True,
    title: str = "",
    description: str = "",
    ctx: Any | None = None,
) -> dict[str, Any]:
    """Insert an image into a Writer page header or footer.

    Anchors ``AS_CHARACTER`` so the image contributes to line height. A
    floating ``AT_CHARACTER`` image does not grow the region, so a logo
    taller than the fixed header height overlaps the body text.

    ``region`` is a ``REGION_PROPS`` key (``header``, ``footer``,
    ``header_first``, ``footer_first``, and the left variants). A
    different-first-page letterhead logo belongs in ``header_first`` /
    ``footer_first`` after the header or footer is on and ``FirstIsShared=False``
    are set together — those are separate ``XText`` objects; writing the shared
    ``header`` never reaches them. Raises ``ToolExecutionError`` with code
    ``INVALID_PARAM`` when a ``_first`` or ``_left`` region is off or shared.
    """
    # page.py is not in the LibrePy bundle (scripts/librepy_bundle_paths.py)
    # but this module is; a top-level import would break LibrePy. Only the
    # header/footer insert needs it.
    from plugin.writer.page import (
        REGION_PROPS,
        header_footer_layout,
        mirrored_region_message,
        page_style_name_for_tool,
        resolve_page_style,
        set_header_footer_auto_height,
        write_lands_in_shared,
    )

    if region not in REGION_PROPS:
        raise ValueError("region must be one of: %s" % ", ".join(REGION_PROPS))

    # Omitted style follows pages in use, same as the page tools: Standard when
    # a page uses it, otherwise the first page's style. Word imports often leave
    # Standard unused, so a logo written there would sit in a header nobody sees.
    style_name = page_style_name_for_tool(model, style_name)

    # Check before WriterCompoundUndo and before any page-style write: every
    # page-style write empties the undo stack, and raising avoids counting a
    # skipped result as a landed edit.
    style = resolve_page_style(model, style_name)
    if write_lands_in_shared(style, region):
        raise ToolExecutionError(mirrored_region_message(region), code="INVALID_PARAM")

    # Decode before any page-style write: GraphicURL accepts a missing file, and
    # turning the region on empties undo (set_header_footer_auto_height).
    _require_decodable_image(ctx, img_path)

    # Enable region + auto-height + embed are separate UNO steps; group them.
    with WriterCompoundUndo(model, _("WriterAgent: Insert image in header/footer")):
        before = header_footer_layout(style, region)
        is_on_prop, text_prop = REGION_PROPS[region]
        was_on = style.getPropertyValue(is_on_prop)
        try:
            # Every page-style write empties the undo stack (set_header_footer_auto_height), so the
            # writes happen only when needed and the result says when one did.
            undo_cleared = not was_on
            if undo_cleared:
                style.setPropertyValue(is_on_prop, True)
            if auto_height and set_header_footer_auto_height(style, region, True):
                undo_cleared = True
            after = header_footer_layout(style, region)

            region_text = style.getPropertyValue(text_prop)
            cursor = region_text.createTextCursorByRange(region_text.getEnd())
            width_units, height_units = visual_helpers.mm_to_units(width_mm, height_mm)
            graphic = _insert_embedded_at_writer_cursor(
                model,
                img_path,
                width_units,
                height_units,
                title,
                description,
                text_cursor=cursor,
                text_container=region_text,
                ctx=ctx,
            )
            return {
                "graphic": graphic,
                "style_name": _page_style_name(style, style_name),
                "region": region,
                "auto_height": bool(auto_height),
                "layout_changed": before != after,
                "undo_cleared": undo_cleared,
            }
        except Exception as e:
            if is_disposal(e):
                raise
            # A failed insert turns a region that was off back off.
            if not was_on:
                best_effort(
                    lambda: style.setPropertyValue(is_on_prop, False),
                    "insert_image_into_header_footer: rollback %s failed" % is_on_prop,
                )
            raise


def _page_style_name(style: Any, requested: str) -> str:
    """Programmatic name of the resolved page style (a display name like
    "Default Page Style" resolves to "Standard"); *requested* if empty."""
    return style.getName() or requested


def cursor_for_writer_view(vc: Any) -> tuple[Any, Any]:
    """Collapsed model cursor at the view cursor, on the host XText.

    Why getStart() first: callers get a collapsed insert position at the
    start of the selection. Use ``clone_text_range(vc)`` instead when both
    ends of the selection matter.

    Why host XText, not ``model.getText()``: a table-cell or frame range
    cannot be cloned through the body ("End of content node doesn't have
    the proper start node"). ``clone_text_range`` stays as the nested
    fallback when getStart() is rejected.
    """
    host = vc.getText()
    try:
        return host, host.createTextCursorByRange(vc.getStart())
    except Exception as e:
        log.debug("cursor_for_writer_view nested clone: %s", e)
        return host, clone_text_range(vc)


def _insert_embedded_at_writer_cursor(
    model: Any,
    img_path: str,
    width: int,
    height: int,
    title: str,
    description: str,
    text_cursor: Any = None,
    text_container: Any = None,
    ctx: Any | None = None,
) -> Any:
    doc_text = (
        text_container
        if text_container is not None
        else (text_cursor.getText() if text_cursor is not None else model.getText())
    )
    file_url = _file_url_for_path(img_path)
    image = _create_embedded_graphic(model, "writer", file_url, ctx=ctx)
    # Headers/footers need AS_CHARACTER so the image contributes to line height
    # and HeaderIsDynamicHeight can grow the region (AT_CHARACTER floats and spills).
    _apply_graphic_properties(
        image,
        width=width,
        height=height,
        title=title,
        description=description,
    )

    if text_cursor is not None:
        insert_recorded_content(model, doc_text, text_cursor, image)
        return image

    view_cursor = model.CurrentController.ViewCursor

    def insert_at_view(vc: Any) -> None:
        host, tc = cursor_for_writer_view(vc)
        insert_recorded_content(model, host, tc, image)

    try:
        insert_at_view(view_cursor)
    except Exception as e:
        log.debug("_insert_embedded_at_writer_cursor fallback: %s", e)
        view_cursor.jumpToStartOfPage()
        insert_at_view(view_cursor)
    return image


# Linked insert falls back to embedding at text_cursor when the view cursor cannot
# be placed on the target range, so dispatch does not drop the image at the user's
# active caret.
def _insert_writer_graphic(
    ctx: Any,
    model: Any,
    img_path: str,
    width: int,
    height: int,
    title: str,
    description: str,
    *,
    text_cursor: Any = None,
    text_container: Any = None,
) -> Any:
    controller = model.CurrentController
    # The view cursor has no text position while the user edits a shape's text, and Print Preview
    # has no view cursor at all. The picture is embedded then, and the selection is not restored:
    # SwXTextView::select of a shape ends that text edit (SdrEndTextEdit,
    # sw/source/uibase/uno/unotxvw.cxx).
    if _should_link_image_path(img_path) and (
        text_cursor is None
        or best_effort(lambda: controller.ViewCursor.getStart(), "_insert_writer_graphic: view cursor is not in text", default=None) is not None
    ):
        def _place() -> bool:
            if text_cursor is not None:
                controller.ViewCursor.gotoRange(text_cursor.getStart(), False)
            return True

        # Without a target the picture goes in at the caret and the view stays there. With one,
        # .uno:InsertGraphic leaves the new picture selected, and the view cursor refuses
        # gotoRange then ("no text selection", SwXTextViewCursor::gotoRange in
        # sw/source/uibase/uno/unotxvw.cxx). KeepViewSelection restores through
        # XSelectionSupplier.select, which leaves frame mode first (SwXTextView::select calls
        # EnterStdMode).
        with KeepViewSelection(controller if text_cursor is not None else None):
            if best_effort(_place, "_insert_writer_graphic: could not place view cursor", default=False):
                graphic = _dispatch_insert_linked_graphic(ctx, model, _file_url_for_path(img_path))
                if graphic is not None:
                    _apply_graphic_properties(graphic, width=width, height=height, title=title, description=description)
                    return graphic
                log.debug("_insert_writer_graphic: linked dispatch failed, embedding")

    return _insert_embedded_at_writer_cursor(
        model,
        img_path,
        width,
        height,
        title,
        description,
        text_cursor=text_cursor,
        text_container=text_container,
        ctx=ctx,
    )


_FRAME_TITLE_HEIGHT_UNITS = 500


# Frame height adds fixed title space, captions insert at frame_text.getEnd(), and
# a failed image insert removes the empty frame because compound undo does not roll
# back on exception.
def _insert_frame(
    ctx: Any,
    model: Any,
    img_path: str,
    width: int,
    height: int,
    title: str,
    description: str,
    *,
    text_cursor: Any = None,
) -> None:
    target = text_cursor if text_cursor is not None else model.CurrentController.ViewCursor
    recording = is_recording_changes(model)
    text_frame = model.createInstance("com.sun.star.text.TextFrame")
    frame_size = Size()
    frame_size.Width = width
    frame_size.Height = height + (_FRAME_TITLE_HEIGHT_UNITS if title else 0)
    text_frame.setSize(frame_size)
    text_frame.setPropertyValue("AnchorType", AS_CHARACTER if recording else AT_FRAME)

    host, insert_cursor = cursor_for_writer_view(target)
    insert_recorded_content(model, host, insert_cursor, text_frame)

    frame_text = text_frame.getText()
    frame_cursor = frame_text.createTextCursor()
    try:
        # The frame's own character carries the Insert redline; a redline inside the
        # frame would let Reject empty it.
        with record_changes(model, False):
            _insert_writer_graphic(
                ctx,
                model,
                img_path,
                width,
                height,
                title,
                description,
                text_cursor=frame_cursor,
                text_container=frame_text,
            )
            if title:
                end = frame_text.createTextCursorByRange(frame_text.getEnd())
                frame_text.insertString(end, "\n" + title, False)
    except Exception:
        log.exception("_insert_frame: image insert failed; removing empty frame")
        try:
            host.removeTextContent(text_frame)
        except Exception:
            log.exception("_insert_frame: could not remove empty frame")
        raise


def _calc_insert_cell(model: Any, page_index: int | None) -> tuple[Any, Any]:
    """Return ``(sheet, cell)`` for anchoring an inserted picture in Calc.

    Uses the top-left cell of the current selection on the active sheet, or A1
    when the selection is not a range (shape or multi-range). Another sheet has
    no selection reachable through UNO, so the picture goes to its A1.
    """
    controller = model.getCurrentController()
    active = controller.getActiveSheet()
    if page_index is None or page_index == active.getRangeAddress().Sheet:
        sheet = active
        cell = selection_top_left_cell(controller, sheet)
    else:
        sheet = model.getSheets().getByIndex(page_index)
        cell = None
    if cell is None:
        cell = sheet.getCellByPosition(0, 0)
    return sheet, cell


def _shape_names(shapes: Any) -> set[str]:
    """Return the Names in *shapes* (a page or group), group members included.

    ``plugin.draw.tree.page_shape_names`` is not used because LibrePy ships this module without ``plugin/draw``.
    """
    names: set[str] = set()
    for i in range(shapes.getCount()):
        shape = shapes.getByIndex(i)
        names.add(shape.getName().strip())
        if shape.supportsService("com.sun.star.drawing.GroupShape"):
            names |= _shape_names(shape)
    return names


def store_picture_names(model: Any, images: list[Any]) -> None:
    """Store a document-unique ``Picture N`` name on each unnamed draw-page picture in *images*.

    Draw/Impress leave ``GraphicObjectShape`` names empty for linked and embedded inserts
    (``sd/source/ui/func/fuinsert.cxx:FuInsertGraphic::DoExecute``), and so do embedded Calc
    inserts. Names of every shape on every page are reserved, group members included, because
    shape tools address all of them by Name.
    """
    unnamed = [image for image in images if not uno_read(lambda: image.getName().strip(), "")]
    if not unnamed:
        return
    pages = model.getDrawPages()
    used = {name for i in range(pages.getCount()) for name in _shape_names(pages.getByIndex(i))}
    index = 1
    for image in unnamed:
        while f"Picture {index}" in used:
            index += 1
        image.setName(f"Picture {index}")
        index += 1


def name_listed_pictures(model: Any, images: list[Any]) -> None:
    """Store names on the unnamed Draw/Impress pictures ``image_list`` is about to report.

    A stored name keeps pointing at its picture when shapes or slides are later deleted,
    grouped or reordered. The modified flag is put back so listing does not ask the user to save.
    """
    was_modified = model.isModified()
    # SdrObject::SetName records an undo step (svx/source/svdraw/svdobj.cxx:753).
    with UndoLock(model):
        store_picture_names(model, images)
    if not was_modified:
        model.setModified(False)


def _insert_image_to_drawpage(
    ctx: Any,
    model: Any,
    inside: str,
    img_path: str,
    width: int,
    height: int,
    title: str,
    description: str,
    page_index: int | None = None,
    x_mm: int | float | None = None,
    y_mm: int | float | None = None,
) -> Any:
    draw_page = visual_helpers.draw_page_for_insert(model, inside, page_index)
    calc_target = _calc_insert_cell(model, page_index) if inside == "calc" else None

    # Embedded, never .uno:InsertGraphic: that command works in the view, so it ends the cell
    # entry the user is typing (ScTabViewShell::ExecDrawIns in sc/source/ui/view/tabvwshb.cxx),
    # and Draw/Impress ask "Confirm Linked Graphic" in a dialog first
    # (FuInsertGraphic::DoExecute in sd/source/ui/func/fuinsert.cxx).
    image = _create_embedded_graphic(model, inside, _file_url_for_path(img_path), ctx=ctx)

    # Draw pages and sheets record nothing for an embedded insert except the new Name, so the
    # whole build stays off the stack and one insert entry is added after it.
    with UndoLock(model):
        _apply_graphic_properties(image, width=width, height=height, title=title, description=description, anchor_type=None)
        draw_page.add(image)
        store_picture_names(model, [image])
        if calc_target is not None:
            sheet, cell = calc_target
            anchor_shape_at_cell(sheet, image, cell)
        else:
            pos = visual_helpers.position_on_draw_page(draw_page, width, height, x_mm, y_mm)
            if not visual_helpers.safe_try_method(image, "setPosition", pos):
                log.debug("_insert_image_to_drawpage: setPosition failed")
    add_shape_insert_undo(model.getUndoManager(), _("WriterAgent: Insert image"), image)
    return image


def picture_undo_target(model: Any, graphic: Any, name: str | None = None) -> "Callable[[], Any | None] | None":
    """Return a finder for ``edit_with_property_undo`` that survives delete-and-undo in Writer.

    Writer records no undo step for a picture rename, so Undo and Redo keep using
    *graphic* while it is still in the document and fall back to looking it up by name
    (across both ``GraphicObjects`` and draw-page pictures) only after delete-and-undo
    recreates it as a new object. Returns ``None``, so the held object is always used,
    outside Writer and for a picture the lookup does not list.
    """
    if not visual_helpers.is_writer_like(visual_helpers.get_visual_doc_type(model)):
        return None
    pic_name = name if name is not None else str(uno_read(lambda: graphic.getName(), "") or "")

    def _listed() -> bool:
        return any(uno_same(entry[1], graphic) for entry in visual_helpers.list_graphic_objects(model, doc_type="writer"))

    # A picture inside a group is not listed, so a lookup by name could hit a different picture.
    if not _listed():
        return None

    def _find() -> Any | None:
        if _listed():
            return graphic
        return visual_helpers.get_graphic_object_by_name(model, pic_name, doc_type="writer") if pic_name else None

    return _find


def picture_undo_names(model: Any, graphic: Any, *, new_graphic: bool) -> tuple[str, ...]:
    """The values of *graphic* LibreOffice records no undo step for when they are set through UNO.

    *new_graphic* is for an edit that replaces the picture data.
    """
    names: tuple[str, ...]
    if visual_helpers.is_writer_like(visual_helpers.get_visual_doc_type(model)):
        # Writer records the rest of a picture frame itself, but not the crop. For a draw-page
        # picture it records only the title and description.
        if not graphic.supportsService(visual_helpers.DRAW_GRAPHIC_SERVICE):
            return ("GraphicCrop",)
        names = ("GraphicCrop", "Size")
    else:
        names = ("GraphicCrop", "Size", "Title", "Description")
    # Every read of Graphic returns a new object (SvxGraphicObject::getPropertyValueImpl,
    # svx/source/unodraw/unoshap2.cxx), so it always looks changed and is watched only when
    # it is replaced. It goes first because a new picture can change the crop and size.
    return ("Graphic", *names) if new_graphic else names


class _SourceNotAssigned(Exception):
    """Aborts a replace so ``edit_with_property_undo`` records nothing."""


# Replacement sets GraphicURL on the existing TextGraphicObject so name, anchor, and
# frame stay put; linked graphic insert is not used for in-place replace.
def replace_graphic_source(
    ctx: Any,
    model: Any,
    graphic: Any,
    img_path: str,
    width_units: int | None = None,
    height_units: int | None = None,
    title: str | None = None,
    description: str | None = None,
) -> bool:
    """Replace an existing graphic's image source in place.

    Image linking is insert-only; replacement always embeds the new image onto
    the existing object, preserving its name, anchor, and frame.
    Passing None or "" for title leaves the current title unchanged. Same for
    description.
    """
    def _replace() -> None:
        file_url = _file_url_for_path(img_path)
        if not _assign_graphic_source(graphic, file_url, ctx=ctx):
            raise _SourceNotAssigned

        _apply_graphic_properties(
            graphic,
            width=width_units,
            height=height_units,
            title=title or "",
            description=description or "",
            anchor_type=None,
        )

        # Clear stale crop: old crop belongs to the old picture.
        if visual_helpers.has_uno_property(graphic, "GraphicCrop"):
            crop = visual_helpers.safe_get_property(graphic, "GraphicCrop")
            if crop is not None and (crop.Top or crop.Bottom or crop.Left or crop.Right):
                crop.Top = crop.Bottom = crop.Left = crop.Right = 0
                visual_helpers.safe_set_property(graphic, "GraphicCrop", crop)

    title_text = _("WriterAgent: Replace image")
    finder = picture_undo_target(model, graphic)
    try:
        with WriterCompoundUndo(model, title_text):
            edit_with_property_undo(model, title_text, [(graphic, picture_undo_names(model, graphic, new_graphic=True), finder)], _replace)
    except _SourceNotAssigned:
        return False
    return True


def _strip_jpeg_app1_app2(data: bytes) -> bytes | None:
    """Drop APP1 (EXIF, XMP) and APP2 (multi-picture index, ICC) segments before SOS.

    LibreOffice's ``JpegReader.cxx`` ignores EXIF resolution/orientation and MPF indices,
    whereas Pillow and Docling honour them—shrinking high-EXIF-DPI scans before OCR,
    rotating ``regions[].box`` out of the exported frame, or adding a truncated MPO page.
    APP0 (JFIF density, which LibreOffice also uses) and APP14 (Adobe colour) stay intact,
    as does everything from SOS (``0xDA``) onward. Returns ``None`` if the JFIF header has
    exactly one zero density value (LibreOffice ignores it; Docling rejects it) or if the
    marker walk hits anything unexpected so the caller falls back to PNG export.
    """
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    out = [data[:2]]
    pos = 2
    end_pos = len(data)
    while True:
        if pos + 2 > end_pos or data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker == 0xFF:
            return None
        if marker == 0xDA:
            out.append(data[pos:])
            return b"".join(out)
        if pos + 4 > end_pos:
            return None
        seg_len = int.from_bytes(data[pos + 2 : pos + 4], "big")
        seg_end = pos + 2 + seg_len
        if seg_len < 2 or seg_end > end_pos:
            return None
        # LibreOffice ignores a JFIF resolution unless both values are non-zero (JpegReader.cxx),
        # whereas Docling rejects one zero value with "Invalid image DPI metadata".
        if (
            marker == 0xE0
            and seg_end >= pos + 16
            and data[pos + 4 : pos + 9] == b"JFIF\0"
            and (data[pos + 12 : pos + 14] == b"\0\0") != (data[pos + 14 : pos + 16] == b"\0\0")
        ):
            return None
        if marker not in (0xE1, 0xE2):
            out.append(data[pos:seg_end])
        pos = seg_end


def _read_original_graphic_bytes(ctx: Any, sm: Any, graphic: Any, max_bytes: int | None) -> bytes | None:
    """Return an uncropped JPEG's original encoded bytes with APP1/APP2 metadata removed.

    Uses ``SvXMLGraphicImportExportHelper`` (``xmloff/source/core/xmlgrhlp.cxx``
    ``GraphicInputStream``): with an empty output mime type, ``createInputStream`` writes
    the graphic's native ``GfxLink`` bytes without re-encoding. Only ``image/jpeg`` is
    passed through (PNG is lossless, so re-exporting avoids APNG and 16-bit greyscale
    failures, and LibreOffice's ``supportNativeWebp()`` is test-only). Returns ``None``
    when the graphic is not a native JPEG, exceeds *max_bytes*, or fails marker stripping.
    """
    if visual_helpers.safe_get_property(graphic, "MimeType", "") != "image/jpeg":
        return None
    helper = sm.createInstanceWithArgumentsAndContext("com.sun.star.comp.Svx.GraphicExportHelper", (), ctx)
    if helper is None:
        return None
    try:
        stream = helper.createInputStream(graphic)
        if stream is None:
            return None
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                n_read, seq = stream.readBytes([], _STREAM_READ_CHUNK_BYTES)
                if not n_read:
                    break
                chunk = seq.value
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    return None
                chunks.append(chunk)
        finally:
            stream.closeInput()
        raw = b"".join(chunks)
        return _strip_jpeg_app1_app2(raw) if raw else None
    finally:
        helper.dispose()


def _store_graphic_to_bytes(gp: Any, graphic: Any, mime: str) -> bytes:
    # Windows cannot reopen a still-open NamedTemporaryFile (sharing /
    # DeleteOnClose). mkstemp + unlink matches image_utils / payload_codec.
    suffix = ".jpg" if mime == "image/jpeg" else ".png"
    fd, tmp_name = tempfile.mkstemp(suffix=suffix)
    os.close(fd)
    try:
        tmp_url = uno.systemPathToFileUrl(tmp_name)
        base_props = (PropertyValue(Name="URL", Value=tmp_url), PropertyValue(Name="MimeType", Value=mime))
        if mime == "image/jpeg":
            # FilterData must travel as a typed Any through uno.invoke; a plain tuple is dropped.
            filter_data = uno_any(
                "[]com.sun.star.beans.PropertyValue",
                (PropertyValue(Name="Quality", Value=JPEG_EXPORT_QUALITY),),
            )
            props = (*base_props, PropertyValue(Name="FilterData", Value=filter_data))
            uno.invoke(gp, "storeGraphic", cast("Any", (graphic, props)))
        else:
            gp.storeGraphic(graphic, base_props)
        with open(tmp_name, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


MIRROR_PROPS = ("HoriMirroredOnEvenPages", "HoriMirroredOnOddPages", "VertMirrored")


def is_at_page(graphic: Any) -> bool:
    """True when graphic is anchored AT_PAGE."""
    return visual_helpers.anchor_type_index(visual_helpers.safe_get_property(graphic, "AnchorType")) == 2


def _writer_anchor_page(doc: Any, obj: Any) -> int | None:
    """1-based physical page number of a Writer graphic's anchor, or None if unavailable."""
    # LibreOffice keeps a stale AnchorPageNo after changing away from AT_PAGE
    # (SwFormatAnchor::PutValue, sw/source/core/layout/atrfrm.cxx:1827).
    if is_at_page(obj):
        page_no = visual_helpers.safe_get_property(obj, "AnchorPageNo")
        if isinstance(page_no, int) and not isinstance(page_no, bool) and page_no > 0:
            return page_no
    anchor = uno_read(lambda: obj.getAnchor(), None)
    ctrl = uno_read(lambda: doc.getCurrentController(), None)
    vc = uno_read(lambda: ctrl.getViewCursor(), None) if ctrl is not None else None
    if anchor is None or ctrl is None or vc is None:
        return None
    with KeepViewSelection(ctrl):
        start = uno_read(lambda: anchor.getStart(), None)
        vc.gotoRange(start if start is not None else anchor, False)
        p = int(vc.getPage())
        return p if p > 0 else None


def writer_mirror_axes(doc: Any, obj: Any) -> tuple[bool, bool]:
    """Return ``(mirror_h, mirror_v)`` for a graphic object's crop edges.

    Writer swaps Left/Right or Top/Bottom when applying ``GraphicCrop`` to a mirrored picture
    (``sw/source/core/graphic/ndgrf.cxx:795-808``). When ``HoriMirroredOnEvenPages`` and
    ``HoriMirroredOnOddPages`` differ, the anchor's physical page number picks which flag
    applies (``OnRightPage()`` in ``sw/source/core/graphic/ndgrf.cxx:753``,
    ``sw/source/core/inc/frame.hxx:757``, ``sw/source/core/graphic/grfatr.cxx:43-55``).
    Draw, Impress, and Calc shapes lack these properties and keep unswapped crop edges
    (``svx/source/svdraw/svdograf.cxx:509-517``).
    """
    h_even, h_odd, mirror_v = (
        bool(visual_helpers.safe_get_property(obj, prop, False)) for prop in MIRROR_PROPS
    )
    if h_even == h_odd:
        return h_odd, mirror_v
    page = _writer_anchor_page(doc, obj)
    if page is None:
        raise ValueError("Cannot determine the page of this picture to apply its even/odd flip; pass crop_box.")
    return (h_even if page % 2 == 0 else h_odd), mirror_v


# export_graphic_object_to_bytes raises RuntimeError when the context, ServiceManager
# or GraphicProvider is missing. The checks are explicit raises, not assert, because
# python -O strips asserts and the failure would surface later as an unclear AttributeError.
def export_graphic_object_to_bytes(
    ctx: Any,
    obj: Any,
    visible_only: bool = False,
    jpeg_fallback_max_bytes: int | None = None,
) -> bytes | None:
    """Export a graphic-bearing UNO object (GraphicObject or GraphicObjectShape) to image bytes.

    With *visible_only*, a cropped picture is cut to its visible pixels first. An uncropped,
    unflipped native JPEG returns its encoded bytes with APP1/APP2 metadata stripped when
    within *jpeg_fallback_max_bytes*. When *jpeg_fallback_max_bytes* is set and a cropped,
    unflipped native JPEG is baked, the baked graphic is stored as JPEG at
    ``JPEG_EXPORT_QUALITY`` instead of PNG. Otherwise the graphic is stored as PNG
    (including when the crop cannot be measured, the visible region is too large to bake, a
    Writer picture is flipped via ``HoriMirroredOnEvenPages`` / ``HoriMirroredOnOddPages`` /
    ``VertMirrored``, the original bytes exceed the limit, or the JPEG marker walk fails).
    When *jpeg_fallback_max_bytes* is set and the PNG exceeds that size, the same graphic is
    stored again as JPEG at ``JPEG_EXPORT_QUALITY`` without re-cropping.
    """
    graphic = visual_helpers.graphic_from_object(obj)
    if graphic is None:
        return None
    if ctx is None:
        # Do not call uno.getComponentContext() here: it can return a different context
        # from the extension's own. get_ctx() returns the extension's component context
        # and is main-thread-only.
        ctx = get_ctx()
    if ctx is None:
        raise RuntimeError("export_graphic_object_to_bytes: no component context")
    sm = ctx.ServiceManager
    if sm is None:
        raise RuntimeError("export_graphic_object_to_bytes: ServiceManager is missing")
    gp = sm.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
    if gp is None:
        raise RuntimeError("export_graphic_object_to_bytes: GraphicProvider is missing")
    if visible_only and not any(
        bool(visual_helpers.safe_get_property(obj, prop, False)) for prop in MIRROR_PROPS
    ):
        crop = visual_helpers.safe_get_property(obj, "GraphicCrop")
        actual_size = visual_helpers.safe_get_property(obj, "ActualSize")
        try:
            region = image_mark.visible_region(crop, actual_size, graphic)
            width_px, height_px = visual_helpers.pixel_size(graphic)
            if region != (0, 0, width_px, height_px):
                # A JPEG source is already lossy, so a PNG of its decoded pixels is about
                # three times larger and slower to write for little OCR benefit. Other
                # sources stay PNG because JPEG would be their first lossy pass.
                source_is_jpeg = (
                    jpeg_fallback_max_bytes is not None
                    and visual_helpers.safe_get_property(graphic, "MimeType", "") == "image/jpeg"
                )
                graphic = image_mark.bake(ctx, graphic, region, [], 0)
                if source_is_jpeg:
                    return _store_graphic_to_bytes(gp, graphic, "image/jpeg")
            else:
                original = _read_original_graphic_bytes(ctx, sm, graphic, jpeg_fallback_max_bytes)
                if original is not None:
                    return original
        except ValueError as exc:
            log.debug("export_graphic_object_to_bytes: exporting full graphic (%s)", exc)
    data = _store_graphic_to_bytes(gp, graphic, "image/png")
    if jpeg_fallback_max_bytes is not None and data and len(data) > jpeg_fallback_max_bytes:
        data = _store_graphic_to_bytes(gp, graphic, "image/jpeg")
    return data


def get_selected_image_base64(model: Any, ctx: Any = None) -> str | None:
    """Returns the base64 encoded data of the currently selected image.

    Works for GraphicObject (Writer) or GraphicObjectShape (Calc/Draw).
    ctx: optional component context (e.g. from chat panel or MainJob). If None, uses get_ctx().
    Use the panel/MainJob ctx for Calc so context-dependent logic works correctly.
    """
    # Use visual_helpers.selected_graphic_object which handles pyuno TextGraphicObject
    # correctly via supportsService / GraphicURL checks.
    obj = visual_helpers.selected_graphic_object(model)
    if obj is None:
        log.debug("get_selected_image_base64: no graphic in selection")
        return None
    png_bytes = export_graphic_object_to_bytes(ctx, obj)
    if png_bytes is None:
        return None
    return base64.b64encode(png_bytes).decode("utf-8")


def store_imported_pictures(pictures: Iterable[Any], *, in_header_footer: bool) -> list[str]:
    """Store the linked ones of the *pictures* an HTML import added; return the addresses of files not loaded.

    ``SwHTMLParser::InsertImage`` (``sw/source/filter/html/htmlgrin.cxx``) links an
    ``<img>`` with a file or web address, so a saved file would not contain the picture. A picture
    stays a link only where ``insert_image`` would link it: outside a header or footer
    (LibreOffice writes a header's linked picture relationship into the wrong .docx part)
    and from a file that ``_should_link_image_path`` accepts.
    """
    missing: list[str] = []
    for graphic in pictures:
        picture = graphic.Graphic
        if not picture.Linked:
            continue
        url = picture.OriginURL
        if url.startswith("file:"):
            if picture.GraphicType == GRAPHIC_EMPTY:
                missing.append(url)
                continue
            # Only a loaded picture's address is converted: fileUrlToSystemPath raises for one
            # with no local path (file://server/share/...), which LibreOffice cannot load either.
            if in_header_footer or not _should_link_image_path(uno.fileUrlToSystemPath(url)):
                # SwXFrame::setPropertyValue (sw/source/core/unocore/unoframe.cxx) reads the
                # file again and keeps its bytes in the document instead of the link.
                graphic.setPropertyValue("GraphicURL", url)
        elif picture.GraphicType != GRAPHIC_EMPTY:
            # A loaded web picture: the layout loads it in a visible document, and reading
            # Graphic loads it in a hidden one. Setting GraphicURL again would download it a
            # second time, and the loaded XGraphic keeps its address, so the document gets a
            # copy decoded from its bytes. A picture with nothing to draw exports no bytes.
            data = export_graphic_object_to_bytes(None, graphic)
            if data:
                graphic.setPropertyValue("Graphic", graphic_from_bytes(get_ctx(), data))
    return missing


# _gallery_dest hashes the source path into the filename when the gallery already
# holds a different file with the same basename, so distinct images are not overwritten.
def _gallery_dest(gallery_dir: Path, img_path: str) -> Path:
    filename = os.path.basename(img_path)
    if not filename or filename in (".", ".."):
        raise ValueError("image path has no filename")
    src_real = os.path.realpath(img_path)
    primary = gallery_dir / filename
    if not primary.exists() or os.path.realpath(str(primary)) == src_real:
        return primary
    stem, ext = os.path.splitext(filename)
    digest = hashlib.sha256(src_real.encode("utf-8")).hexdigest()[:8]
    return gallery_dir / f"{stem}-{digest}{ext}"


def add_image_to_gallery(ctx: Any, img_path: str) -> None:
    try:
        psettings = ctx.getValueByName("/singletons/com.sun.star.util.thePathSettings")
        gallery_dir = Path(uno.fileUrlToSystemPath(psettings.Storage_writable)) / GALLERY_NAME
        os.makedirs(gallery_dir, exist_ok=True)

        target_path = _gallery_dest(gallery_dir, img_path)
        if os.path.realpath(img_path) != os.path.realpath(str(target_path)):
            shutil.copy2(img_path, target_path)

        themes_list = ctx.ServiceManager.createInstanceWithContext("com.sun.star.gallery.GalleryThemeProvider", ctx)

        if themes_list.hasByName(GALLERY_NAME):
            theme = themes_list.getByName(GALLERY_NAME)
        else:
            theme = themes_list.insertNewByName(GALLERY_NAME)

        theme.insertURLByIndex(uno.systemPathToFileUrl(str(target_path)), -1)
        theme.update()
    except Exception:
        log.exception("Failed to add to gallery")
