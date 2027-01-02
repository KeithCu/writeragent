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
"""Writer image generation and editing tools.

The ten image tools stay separate; an action-union schema is not the plan.
"""

import base64
from dataclasses import dataclass
import hashlib
import logging
import os
from functools import partial
import tempfile
import time
from typing import Any, cast
import uno
from com.sun.star.awt import Size
from com.sun.star.text import GraphicCrop

from plugin.framework.errors import (
    NetworkError,
    ToolExecutionError,
    make_tool_error,
    name_miss_details,
    reraise_if_disposed,
    resolve_exception_message,
    uno_read,
)
from plugin.framework.i18n import _
from plugin.framework.queue_executor import main
from plugin.framework.send_cancellation import SendCancellation, is_cancelled
from plugin.framework.tool_schema import page_index_param
from plugin.framework.uno_context import supports_service
from ..specialized_base import ToolWriterImageBase, enum_param

from .image_utils import (
    IMAGE_DOWNLOAD_MAX_BYTES,
    ImageService,
    fetch_image_url,
    unlink_temp_paths,
)
from . import image_mark, image_tools
from plugin.framework.config import get_config
from plugin.framework.config_schema import DEFAULT_IMAGE_BASE_SIZE
from plugin.framework.client.base_provider_shim import canonical_aspect_ratio, closest_aspect_label
from plugin.framework.client.model_fetcher import get_image_model
from plugin.framework.model_lru import update_lru_history
from plugin.doc.document_research import list_nearby_files
from plugin.doc.paragraph_search import paragraph_entries
from plugin.doc import visual_helpers
from plugin.doc.agent_undo import track_tool_undo
from plugin.doc.compound_undo import edit_with_property_undo, undo_titles
from plugin.doc.text_helpers import KeepViewSelection
from plugin.doc.undo import commit_or_rollback_mutation
from plugin.writer.recorded_edit import flag_style_unreviewed, flag_tracked, flag_untracked, record_write
from plugin.writer.page import (
    OMITTED_PAGE_STYLE_DESCRIPTION,
    attach_unused_page_style_note,
    flag_page_style_undo_cleared,
    page_style_error,
)
from plugin.writer.specialized.textframes import align_paragraph, inline_alignment, text_content_anchor
from plugin.writer.target_resolver import request_selection_range
from .image_tools import (
    add_image_to_gallery,
    cursor_for_writer_view,
    export_graphic_object_to_bytes,
    insert_image,
    insert_image_at_locator,
    insert_image_into_header_footer,
    replace_graphic_source,
)

# Queue pickup bound for document mutations when bytes are already in hand.
# Independent of the HTTP read budget so a short network timeout doesn't drop an insert.
_DOCUMENT_MARSHAL_TIMEOUT_SEC = 120.0

log = logging.getLogger("writeragent.writer")


def _flag_untracked_replace(result: dict[str, Any], doc: Any) -> None:
    flag_untracked(
        result,
        doc,
        _("LibreOffice cannot record replacing a picture in place as a tracked change, so it was replaced directly and cannot be rejected (Ctrl+Z undoes it). Tell the user."),
    )


def _pinned_writer_cursor(ctx: Any) -> Any:
    """Clone a model cursor at the pinned or live Writer selection so it stays put while the user moves the caret.

    Returns None when no text cursor can be made (for example, a graphic, frame,
    shape, or cell block is selected, where ``vc.getText()`` throws), so image edits
    still run and body inserts fall back to the view-cursor handler.
    """
    if not visual_helpers.is_writer_like(visual_helpers.get_visual_doc_type(ctx.doc)):
        return None
    rng = request_selection_range(ctx)
    if rng is None:
        return None
    return uno_read(lambda: cursor_for_writer_view(rng)[1], None)


def _live_or_none_cursor(cursor: Any) -> Any:
    """Re-probe a pinned cursor before inserting; None falls back to the live caret if its host was deleted."""
    if cursor is None:
        return None
    return uno_read(lambda: cursor_for_writer_view(cursor)[1], None)


def _orient_number(raw: Any) -> int | None:
    # 0 is HoriOrientation.NONE. Do not treat 0 as missing.
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return int(raw)


def _fill_missing_dimension(
    width: Any,
    height: Any,
    base_width: Any,
    base_height: Any,
    *,
    ndigits: int | None = None,
    minimum: int | None = None,
) -> tuple[Any, Any]:
    """Fill the one missing side from base_width:base_height. Both or neither given are returned as-is."""
    if width is not None and height is not None:
        return width, height

    def _scaled(value: float) -> Any:
        out = round(value, ndigits) if ndigits is not None else int(round(value))
        return out if minimum is None else max(minimum, out)

    if width is not None:
        return width, (_scaled(width * base_height / base_width) if base_width else base_height)
    if height is not None:
        return (_scaled(height * base_width / base_height) if base_height else base_width), height
    return base_width, base_height


def _explicit_generation_size(
    width: int | None,
    height: int | None,
    base_w: int,
    base_h: int,
) -> tuple[int, int, str | None]:
    final_w, final_h = _fill_missing_dimension(width, height, base_w, base_h)
    return final_w, final_h, canonical_aspect_ratio(final_w, final_h)


def resolve_generation_size(
    base_size: int,
    aspect: str | None,
    width: int | None = None,
    height: int | None = None,
) -> tuple[int, int, str | None]:
    """Resolve pixel dimensions and wire aspect ratio for image generation."""
    normalized = (canonical_aspect_ratio(named=aspect) if aspect else None) or "1:1"

    num, den = map(int, normalized.split(":"))

    if width is not None or height is not None:
        return _explicit_generation_size(width, height, num, den)

    if num > den:
        final_w = int(base_size * num / den)
        final_h = base_size
    elif num < den:
        final_w = base_size
        final_h = int(base_size * den / num)
    else:
        final_w = base_size
        final_h = base_size

    final_w = (final_w // 64) * 64 or 64
    final_h = (final_h // 64) * 64 or 64

    wire_ratio = canonical_aspect_ratio(final_w, final_h)
    return final_w, final_h, wire_ratio


def _short_edge_for_ratio(long_edge: int, ideal_short: float, expected: float, *, width_is_long: bool) -> int:
    """Nearest 64px short edge that ``canonical_aspect_ratio`` still maps to ``expected``.

    Flooring the ideal side (create's ``(n // 64) * 64``) can leave the 7%
    window, and OpenRouter then sends a raw ``size`` instead of ``aspect_ratio``.
    """
    center = max(1, int(round(ideal_short / 64.0)))
    cands: list[tuple[float, int, int]] = []
    for offset in range(-5, 6):
        multiple = center + offset
        if multiple < 1:
            continue
        short = multiple * 64
        width, height = (long_edge, short) if width_is_long else (short, long_edge)
        gap = abs((width / height) / expected - 1)
        cands.append((gap, offset, short))
    return min(cands, key=lambda c: (c[0] > 0.07, c[0], abs(c[1]), c[1] < 0))[2]


def resolve_edit_generation_size(base_size: int, src_width: int, src_height: int) -> tuple[int, int, str | None]:
    """Output pixels for an edit. The long edge follows ``base_size``, not the file.

    The selection's pixel count is not a vendor tier. People edit phone photos,
    screenshots, and logos, and a JPEG often has no ``SizePixel``. Sizing from the
    on-page frame (capped at 135mm, ~510px) would make ``canonical_resolution`` pick
    ``resolution`` ``512``, which gemini-3.1-flash-lite-image rejects (``Accepted: 1K``).
    The source bytes
    are not resized. The long edge is ``base_size`` (not the create-path short
    edge, which turns 16:9 at 1024 into ~1792px and a ``2K`` tier). The closest
    standard aspect is used even past the 7% window, so a 1:2 photo becomes
    9:16 instead of a raw WxH ``size``.
    """
    if src_width < 1 or src_height < 1:
        src_width, src_height = 1, 1
    label = closest_aspect_label(src_width, src_height) or "1:1"
    num, den = (int(part) for part in label.split(":"))
    long_edge = max(64, int(round((base_size if base_size > 0 else 64) / 64.0)) * 64)
    expected = num / den
    width_is_long = num >= den
    ideal_short = long_edge * den / num if width_is_long else long_edge * num / den
    short = _short_edge_for_ratio(long_edge, ideal_short, expected, width_is_long=width_is_long)
    width, height = (long_edge, short) if width_is_long else (short, long_edge)
    return width, height, canonical_aspect_ratio(width, height) or label


@dataclass(frozen=True)
class _EditSource:
    """The selected graphic that image_generate edits (img2img)."""

    obj: Any  # the selected graphic object; replaced in place after generation
    png: bytes  # exported PNG bytes
    width_px: int  # native pixels (or derived from the frame / default base size)
    height_px: int
    frame_w: int  # on-page frame size in 1/100 mm
    frame_h: int


def _read_edit_source(ctx: Any) -> _EditSource | None:
    # Export failures propagate. execute_safe logs once and maps them
    # to TOOL_EXECUTION_ERROR, or DOCUMENT_DISPOSED. An empty export
    # is "no selection", not a failed read.
    obj = visual_helpers.selected_graphic_object(ctx.doc)
    if obj is None:
        return None
    try:
        png_bytes = export_graphic_object_to_bytes(ctx.ctx, obj)
    except Exception as exc:
        reraise_if_disposed(exc)
        raise
    if not png_bytes:
        return None

    # Native pixel size for generation resolution
    graphic = visual_helpers.graphic_from_object(obj)
    nw, nh = None, None
    if graphic is not None:
        try:
            px = visual_helpers.safe_get_property(graphic, "SizePixel")
            if px is not None and px.Width > 0 and px.Height > 0:
                nw, nh = int(px.Width), int(px.Height)
        except Exception as ex:
            reraise_if_disposed(ex)
            log.debug("Failed to read SizePixel: %s", ex)

    # Frame size in 1/100 mm for on-page display
    frame_w, frame_h = None, None
    try:
        size = obj.getSize()
        if size.Width > 0 and size.Height > 0:
            frame_w, frame_h = int(size.Width), int(size.Height)
    except Exception as ex:
        reraise_if_disposed(ex)
        log.debug("Failed to read frame size: %s", ex)

    if nw is None or nh is None:
        if frame_w is not None and frame_h is not None:
            nw, nh = visual_helpers.units_to_px(frame_w, frame_h)
        else:
            nw, nh = DEFAULT_IMAGE_BASE_SIZE, DEFAULT_IMAGE_BASE_SIZE
    if frame_w is None or frame_h is None:
        frame_w, frame_h = visual_helpers.px_to_display_units(nw, nh)

    return _EditSource(obj, png_bytes, nw, nh, frame_w, frame_h)


class ImageGenerate(ToolWriterImageBase):
    """Generate a new image from a prompt, or edit an existing image (Img2Img)."""

    name: str | None = "image_generate"
    description: str = (
        "Generate an image from a text prompt using the Settings endpoint and insert it. "
        "To edit an existing image, pass source_image='selection' (or omit it while a graphic is selected)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "Descriptive prompt for image generation or editing"},
            "source_image": {"type": "string", "description": (
                "Optional. Use 'selection' to edit the currently selected image (Img2Img). "
                "Omit while a graphic is selected to edit in place; omit with no selection to create a new image."
            )},
            "aspect_ratio": {
                "type": "string",
                "enum": ["square", "landscape_16_9", "portrait_9_16", "landscape_3_2", "portrait_2_3", "1:1", "4:3", "3:4", "16:9", "9:16"],
                "description": "Omit to use the aspect ratio set in Settings.",
            },
            "base_size": {
                "type": "integer",
                "description": (
                    "Generate resolution in pixels (> 0). Omit to use the size set in Settings. "
                    "On-page display is capped independently (~135mm longer edge)."
                ),
            },
            "width": {"type": "integer", "description": "Optional width in pixels (> 0). Overrides base_size / aspect_ratio resolution."},
            "height": {"type": "integer", "description": "Optional height in pixels (> 0). Overrides base_size / aspect_ratio resolution."},
            "image_model": {"type": "string", "description": "Override Settings image model for this request (endpoint / OpenRouter)."},
        },
        "required": ["prompt"],
    }
    is_mutation: bool | None = True
    long_running: bool = True

    def is_async(self) -> bool:
        """HTTP generation runs on the tool worker; UNO is marshalled in execute()."""
        return True

    def execute(self, ctx: Any, **args: Any) -> Any:
        prompt = args.get("prompt", "")

        dim_err = _validate_dimensions(args, ("base_size", "width", "height"))
        if dim_err:
            return dim_err

        status_callback = ctx.status_callback
        cancel = ctx.send_cancellation
        mt_timeout = get_config("request_timeout")
        add_to_gallery = bool(get_config("image_auto_gallery"))
        add_frame = bool(get_config("image_insert_frame"))

        source_image = args.get("source_image")
        if source_image is not None:
            source_image = source_image.strip() or None

        if source_image is not None and source_image.lower() != "selection":
            return self._tool_error(
                "Invalid source_image: only 'selection' or omitted is supported.",
                code="INVALID_PARAM",
                parameter="source_image",
            )

        # Peek selection when the caller asked to edit, or omitted source_image
        # (omitted + selected graphic -> img2img; omitted + no selection -> create).
        # Capture the Writer caret before the slow generate so a mid-generate
        # caret move does not redirect the insert.
        def _prepare_writer_and_source() -> tuple[_EditSource | None, Any]:
            return _read_edit_source(ctx), _pinned_writer_cursor(ctx)

        source, pinned_cursor = main.run(_prepare_writer_and_source, timeout=mt_timeout)
        if source is not None and len(source.png) > IMAGE_DOWNLOAD_MAX_BYTES:
            return self._tool_error(
                "Selected image is larger than %d MB; crop it or choose a smaller image to edit."
                % (IMAGE_DOWNLOAD_MAX_BYTES // (1024 * 1024)),
                code="INVALID_PARAM",
                parameter="source_image",
            )
        if source_image is not None and source is None:
            return self._tool_error("No image selected. Please select an image in the document first.", code="NO_SELECTION", action="edit_image")

        base_size = args.get("base_size", get_config("image_base_size"))
        gen_kwargs: dict[str, Any] = {}
        image_model = args.get("image_model")
        if image_model:
            gen_kwargs["image_model"] = image_model

        if source is not None:
            gen_kwargs["source_image"] = base64.b64encode(source.png).decode("ascii")
            # Omitted size is the Settings base-size grid. The file's pixels
            # and the on-page frame only supply the aspect. An explicit side
            # still scales from the selection, and the retry drops a tier the
            # model rejects.
            if args.get("width") is None and args.get("height") is None:
                width, height, wire_ratio = resolve_edit_generation_size(base_size, source.width_px, source.height_px)
            else:
                width, height, wire_ratio = _explicit_generation_size(
                    args.get("width"), args.get("height"), source.width_px, source.height_px
                )
        else:
            aspect = args.get("aspect_ratio") or get_config("image_default_aspect")
            width, height, wire_ratio = resolve_generation_size(
                base_size,
                aspect,
                width=args.get("width"),
                height=args.get("height"),
            )

        image_svc = ImageService(ctx.ctx)

        try:
            paths, error_msg = image_svc.generate_image(
                prompt,
                width=width,
                height=height,
                aspect_ratio=wire_ratio,
                status_callback=status_callback,
                cancel=cancel,
                **gen_kwargs,
            )
        except ToolExecutionError as exc:
            if exc.code == "USER_STOPPED":
                return self._tool_error(str(exc), code="USER_STOPPED")
            raise

        if not paths:
            return self._tool_error(error_msg or "No image returned.", code="PROVIDER_ERROR", provider="endpoint")

        img_path = paths[0]

        def _insert_or_replace() -> dict[str, Any]:
            # Bytes are already in hand. Stop may abort the network wait above;
            # it does not skip this document insert.
            with track_tool_undo(ctx.doc):
                return _insert_or_replace_body()

        def _insert_or_replace_body() -> dict[str, Any]:
            insert_cursor = _live_or_none_cursor(pinned_cursor)
            if source is not None:
                replaced = False
                try:
                    replaced = replace_graphic_source(
                        ctx.ctx,
                        ctx.doc,
                        source.obj,
                        img_path,
                        source.frame_w,
                        source.frame_h,
                        title=prompt,
                        description="Edited by endpoint",
                    )
                    if replaced and add_to_gallery:
                        add_image_to_gallery(ctx.ctx, img_path)
                except Exception as ex:
                    reraise_if_disposed(ex)
                    log.debug("replace_graphic_source failed: %s", ex)

                res = {"status": "ok", "message": "Image edited and inserted from endpoint."}
                if not replaced:
                    size_units = (source.frame_w, source.frame_h)
                    _res, recorded = record_write(
                        ctx.doc,
                        ctx.ctx,
                        lambda: insert_image(
                            ctx.ctx,
                            ctx.doc,
                            img_path,
                            width,
                            height,
                            title=prompt,
                            description="Edited by endpoint",
                            add_to_gallery=add_to_gallery,
                            add_frame=add_frame,
                            size_units=size_units,
                            text_cursor=insert_cursor,
                        ),
                    )
                    if recorded:
                        flag_tracked(res)
                    return res
                _flag_untracked_replace(res, ctx.doc)
                return res
            _res, recorded = record_write(
                ctx.doc,
                ctx.ctx,
                lambda: insert_image(
                    ctx.ctx,
                    ctx.doc,
                    img_path,
                    width,
                    height,
                    title=prompt,
                    description="Generated by endpoint",
                    add_to_gallery=add_to_gallery,
                    add_frame=add_frame,
                    text_cursor=insert_cursor,
                ),
            )
            res = {"status": "ok", "message": "Image generated and inserted from endpoint."}
            if recorded:
                flag_tracked(res)
            return res

        # main.run defaults bound_scope to the current send scope, so Stop would
        # cancel the queued insert after the bytes are downloaded. bound_scope=None
        # keeps a finished download from turning into an error.
        try:
            result = main.run(_insert_or_replace, timeout=_DOCUMENT_MARSHAL_TIMEOUT_SEC, bound_scope=None)
        finally:
            unlink_temp_paths(paths)

        image_model_used = str(args.get("image_model") or get_image_model() or "").strip()
        if image_model_used:
            endpoint = str(get_config("endpoint") or "").strip()
            update_lru_history(image_model_used, "image_model_lru", endpoint)

        return result


def _download_for_tool(
    url: str,
    *,
    force: bool = False,
    cancel: SendCancellation | None = None,
) -> str | dict[str, Any]:
    try:
        return _download_image_to_cache(url, force=force, cancel=cancel)
    except Exception as exc:
        if (isinstance(exc, NetworkError) and exc.code == "STOPPED") or is_cancelled(cancel):
            return make_tool_error("Image download stopped by user.", code="USER_STOPPED", url=url)
        log.exception("image download failed")
        return make_tool_error("Could not download image: %s" % exc, code="DOWNLOAD_FAILED", url=url)


# When only width_mm or height_mm is given, the other dimension scales proportionally
# from the current graphic size so aspect ratio is preserved instead of pinning one
# side at an absolute size.
def _replacement_size_units(
    current_width: int,
    current_height: int,
    width_mm: int | float | None,
    height_mm: int | float | None,
) -> tuple[int, int]:
    if width_mm is None and height_mm is None:
        return int(current_width), int(current_height)
    width_units = visual_helpers.mm_to_unit(width_mm) if width_mm is not None else None
    height_units = visual_helpers.mm_to_unit(height_mm) if height_mm is not None else None
    width_units, height_units = _fill_missing_dimension(
        width_units, height_units, current_width, current_height, minimum=1
    )
    return int(width_units), int(height_units)


# ------------------------------------------------------------------
# ImageListNearbyFiles
# ------------------------------------------------------------------


class ImageListNearbyFiles(ToolWriterImageBase):
    """List image files in the active document's directory (images delegate only)."""

    name: str | None = "image_list_nearby_files"
    description: str = (
        "List image files (.png, .jpg, .jpeg, .gif, .webp, .bmp, .svg) in the same folder as the active document "
        "(newest first). Excludes the active file. Use returned path with image_insert or image_replace. "
        "Optional filter is a case-insensitive substring on the basename."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "filter": {"type": "string", "description": "Optional basename substring (e.g. 'logo')."},
        },
        "required": [],
    }

    is_mutation: bool | None = False

    def is_async(self) -> bool:
        return True

    def execute(self, ctx: Any, **kwargs: Any) -> Any:
        filt = kwargs.get("filter")

        def _run() -> dict[str, Any]:
            return list_nearby_files(ctx.ctx, ctx.doc, name_filter=filt, file_kind="images")

        return main.run(_run, timeout=60.0)


# ------------------------------------------------------------------
# ImageList
# ------------------------------------------------------------------


def _paragraph_index_for(
    doc_svc: Any,
    anchor: Any,
    para_ranges: Any,
    text_obj: Any,
    entries: Any = None,
) -> int:
    placed = doc_svc.find_paragraph_for_range(anchor, para_ranges, text_obj, entries=entries)
    return placed if placed is not None else -1


class ImageList(ToolWriterImageBase):
    """List all images/graphic objects in the document."""

    name: str | None = "image_list"
    description: str = (
        "List all images/graphic objects in the document with name, dimensions, title, and description."
        " On Writer, an entry includes page (0-based: the user's page 2 is page=1) when its page is known."
        " shape_index is the object's draw-page index on Writer (for deleting it via the shapes domain);"
        " Writer also lists pictures that are draw shapes (rotated or effect pictures from Word files)."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}


    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        doc = ctx.doc
        doc_type = visual_helpers.get_visual_doc_type(doc)
        is_draw = doc_type in ("draw", "impress")
        is_writer = visual_helpers.is_writer_like(doc_type)
        graphics_names = visual_helpers.list_graphic_objects(doc, doc_type=doc_type)
        if is_draw:
            image_tools.name_listed_pictures(doc, [graphic for _name, graphic in graphics_names])
            graphics_names = visual_helpers.list_graphic_objects(doc, doc_type=doc_type)

        doc_svc = ctx.services.document
        para_ranges = None
        text_obj = None
        entries = None
        if is_writer:
            para_ranges = doc_svc.get_paragraph_ranges(doc)
            entries = paragraph_entries(para_ranges)
            text_obj = doc.getText()

        images = []
        skipped: list[dict[str, str]] = []

        ctrl = None
        vc = None
        selection_guard: KeepViewSelection | None = None
        vc_saved_attempted = False

        try:
            for item in graphics_names:
                name, graphic = item
                try:
                    size = graphic.getSize()
                    title = visual_helpers.safe_get_property(graphic, "Title", "")
                    description = visual_helpers.safe_get_property(graphic, "Description", "")

                    # Read anchor once and reuse for paragraph index and page
                    anchor = None
                    paragraph_index = -1
                    if is_writer:
                        try:
                            anchor = graphic.getAnchor()
                            if anchor is not None and para_ranges is not None:
                                paragraph_index = _paragraph_index_for(doc_svc, anchor, para_ranges, text_obj, entries=entries)
                        except Exception as exc:
                            reraise_if_disposed(exc)

                    entry = {
                        "name": name,
                        "width_mm": size.Width / 100.0,
                        "height_mm": size.Height / 100.0,
                        "width_100mm": size.Width,
                        "height_100mm": size.Height,
                        "title": title,
                        "description": description,
                        "paragraph_index": paragraph_index,
                    }
                    if is_draw:
                        try:
                            pos = graphic.getPosition()
                            entry["x_mm"] = pos.X / 100.0
                            entry["y_mm"] = pos.Y / 100.0
                        except Exception as exc:
                            reraise_if_disposed(exc)
                    elif is_writer:
                        if image_tools.is_at_page(graphic):
                            page_no = visual_helpers.safe_get_property(graphic, "AnchorPageNo", 0)
                            try:
                                p = int(page_no)
                                # 0 = unset/not laid out; LibreOffice pages are 1-based.
                                if p > 0:
                                    entry["page"] = p - 1
                            except (TypeError, ValueError):
                                pass
                        else:
                            if not vc_saved_attempted:
                                vc_saved_attempted = True
                                try:
                                    ctrl = doc.getCurrentController()
                                    vc = ctrl.getViewCursor() if ctrl is not None else None
                                    selection = ctrl.getSelection() if ctrl is not None and vc is not None else None
                                    # Skip a shape selection because select() of a shape ends a text
                                    # edit inside it (SdrEndTextEdit in SwXTextView::select,
                                    # sw/source/uibase/uno/unotxvw.cxx), and skip None (e.g. a
                                    # selected media object or a comment being edited) because there
                                    # is nothing to put back.
                                    if selection is not None and not supports_service(
                                        selection, "com.sun.star.drawing.ShapeCollection"
                                    ):
                                        guard = KeepViewSelection(ctrl)
                                        guard.__enter__()
                                        selection_guard = guard
                                except Exception as exc:
                                    reraise_if_disposed(exc)
                                    selection_guard = None
                            try:
                                if selection_guard is not None and anchor is not None:
                                    assert ctrl is not None and vc is not None
                                    start = anchor.getStart()
                                    if start is not None and ctrl.select(start):
                                        try:
                                            p = int(vc.getPage())
                                            # 0 = unset/not laid out; LibreOffice pages are 1-based.
                                            if p > 0:
                                                entry["page"] = p - 1
                                        except (TypeError, ValueError):
                                            pass
                            except Exception as exc:
                                reraise_if_disposed(exc)

                    for attr, val in (
                        ("sheet_index", item.sheet_index),
                        ("sheet_name", item.sheet_name),
                        ("shape_index", item.shape_index),
                    ):
                        if val is not None:
                            entry[attr] = val
                    images.append(entry)
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.exception("image_list: could not read '%s'", name)
                    skipped.append({"name": name, "error": resolve_exception_message(exc)})
        finally:
            if selection_guard is not None:
                selection_guard.__exit__(None, None, None)

        result: dict[str, Any] = {"status": "ok", "images": images, "count": len(images)}
        if skipped:
            result["skipped"] = skipped
        return result


# ------------------------------------------------------------------
# ImageGetInfo
# ------------------------------------------------------------------


def _image_not_found(image_name: str) -> dict[str, Any]:
    return make_tool_error(
        "Image '%s' not found or document does not support graphic objects." % image_name,
        code="IMAGE_NOT_FOUND",
        image_name=image_name,
        **name_miss_details(image_name, [], "image_list"),
    )


def _resolve_graphic(ctx: Any, image_name: str, sheet_index: int | None = None) -> tuple[Any, dict[str, Any] | None]:
    try:
        graphic = visual_helpers.get_graphic_object_by_name(ctx.doc, image_name, sheet_index=sheet_index)
    except visual_helpers.AmbiguousGraphicNameError as exc:
        sheets = exc.sheet_indices
        shapes = exc.shape_indices
        extra: dict[str, Any] = {"image_name": image_name, "sheet_indices": sheets, "sheets": sheets}
        if shapes:
            extra["shape_indices"] = shapes
        return None, make_tool_error(str(exc), code="AMBIGUOUS_NAME", **extra)
    if not graphic:
        return None, _image_not_found(image_name)
    return graphic, None


def _validate_dimensions(
    kwargs: dict[str, Any], keys: tuple[str, ...] = ("width_mm", "height_mm")
) -> dict[str, Any] | None:
    for key in keys:
        val = kwargs.get(key)
        if val is not None and val <= 0:
            return make_tool_error("%s must be greater than 0." % key, code="INVALID_PARAM", parameter=key)
    return None


class ImageGetInfo(ToolWriterImageBase):
    """Get detailed info about a specific image."""

    name: str | None = "image_get_info"
    description: str = "Get detailed info about a specific image: URL, dimensions (mm, and width_px/height_px of the picture itself), anchor type, orientation, crop (crop_mm, mm trimmed per edge), hyperlink_url (the image link, including an internal target), and paragraph index."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the image (from image_list)."},
            "sheet_index": {"type": "integer", "description": "Optional 0-based sheet index on Calc."},
        },
        "required": ["name"],
    }


    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        image_name = kwargs["name"]
        sheet_index = kwargs.get("sheet_index")

        graphic, err = _resolve_graphic(ctx, image_name, sheet_index=sheet_index)
        if err is not None:
            return err

        size = graphic.getSize()

        # GraphicObjectFillBitmap is an XGraphic, not a URL, and str() of it is a pyuno repr.
        # Keep GraphicURL only when it is a string.
        raw_url = visual_helpers.safe_get_property(graphic, "GraphicURL", "")
        graphic_url = raw_url if isinstance(raw_url, str) else ""

        anchor_type = visual_helpers.anchor_type_index(visual_helpers.safe_get_property(graphic, "AnchorType", None))

        hori_orient = _orient_number(visual_helpers.safe_get_property(graphic, "HoriOrient", None))
        vert_orient = _orient_number(visual_helpers.safe_get_property(graphic, "VertOrient", None))

        title = visual_helpers.safe_get_property(graphic, "Title", "")
        description = visual_helpers.safe_get_property(graphic, "Description", "")

        # Pixel frame that image_crop_and_highlight boxes refer to.
        width_px = height_px = None
        source = visual_helpers.graphic_from_object(graphic)
        if source is not None:
            try:
                width_px, height_px = visual_helpers.pixel_size(source)
            except Exception as exc:
                reraise_if_disposed(exc)

        # Crop (mm trimmed from each edge), so a reader/agent can see and adjust it.
        crop_mm = None
        try:
            cc = graphic.getPropertyValue("GraphicCrop")
            if cc is not None and (cc.Top or cc.Bottom or cc.Left or cc.Right):
                crop_mm = {"top": cc.Top / 100.0, "bottom": cc.Bottom / 100.0, "left": cc.Left / 100.0, "right": cc.Right / 100.0}
        except Exception as exc:
            reraise_if_disposed(exc)

        # HyperLinkURL on the graphic reports footer/button links LibreOffice stores on
        # the frame; omitting it makes linked images look unlinked in tool output.
        raw_link = visual_helpers.safe_get_property(graphic, "HyperLinkURL", "")
        hyperlink_url = raw_link if isinstance(raw_link, str) else ""

        # Paragraph index via anchor
        paragraph_index = -1
        is_writer = visual_helpers.is_writer_like(visual_helpers.get_visual_doc_type(ctx.doc))
        if is_writer:
            try:
                anchor = graphic.getAnchor()
                doc_svc = ctx.services.document
                para_ranges = doc_svc.get_paragraph_ranges(ctx.doc)
                text_obj = ctx.doc.getText()
                paragraph_index = _paragraph_index_for(doc_svc, anchor, para_ranges, text_obj)
            except Exception as exc:
                reraise_if_disposed(exc)

        return {
            "status": "ok",
            "image_name": image_name,
            "graphic_url": graphic_url,
            "width_mm": size.Width / 100.0,
            "height_mm": size.Height / 100.0,
            "width_100mm": size.Width,
            "height_100mm": size.Height,
            "width_px": width_px,
            "height_px": height_px,
            "anchor_type": anchor_type,
            "hori_orient": hori_orient,
            "vert_orient": vert_orient,
            "title": title,
            "description": description,
            "crop_mm": crop_mm,
            "hyperlink_url": hyperlink_url,
            "paragraph_index": paragraph_index,
        }


# ------------------------------------------------------------------
# ImageSetProperties
# ------------------------------------------------------------------


# Friendly position names -> UNO orientation constants. Imported by name (never hard-coded ints) so
# the values always match this LibreOffice build. Resolved lazily in _resolve_orient().
_HORI_ORIENT_NAMES = ("left", "center", "right")
_VERT_ORIENT_NAMES = ("top", "center", "bottom")


def _resolve_orient(value: Any, axis: str) -> tuple[Any | None, str | None]:
    """Map a friendly position to a UNO orientation constant. *axis* is 'hori' or 'vert'.

    Accepts a name ('left'/'center'/'right' for hori; 'top'/'center'/'bottom' for vert; 'centre' ok)
    OR a raw UNO integer constant (back-compat). Returns (constant, None) on success or
    (None, error_message) on an unknown name."""
    if isinstance(value, bool):  # guard: bool is an int subclass
        return None, "orientation must be a position name or an integer, not a boolean."
    if isinstance(value, int):
        return value, None  # raw UNO constant — pass through (back-compat)
    if not isinstance(value, str):
        return None, "orientation must be a position name (e.g. 'center') or an integer."
    name = value.strip().lower()
    if name == "centre":
        name = "center"
    valid = _HORI_ORIENT_NAMES if axis == "hori" else _VERT_ORIENT_NAMES
    if name not in valid:
        return None, f"unknown {axis} position '{value}'. Use one of: {', '.join(valid)}."
    group = "com.sun.star.text.HoriOrientation" if axis == "hori" else "com.sun.star.text.VertOrientation"
    member = name.upper()  # left/center/right/top/bottom -> LEFT/CENTER/RIGHT/TOP/BOTTOM
    return uno.getConstantByName("%s.%s" % (group, member)), None


_CROP_KEYS = ("crop_top_mm", "crop_bottom_mm", "crop_left_mm", "crop_right_mm")


def _resolve_crop_edges(kwargs: Any, current: Any) -> tuple[int, int, int, int]:
    """Return (top, bottom, left, right) in 1/100 mm for the GraphicCrop struct. Each crop_*_mm
    given (in mm) overrides that edge; edges not passed keep their current value. `current` is the
    existing crop as a 4-tuple (top, bottom, left, right) in 1/100 mm. Pure — unit-testable."""
    def _edge(key: str, cur: Any) -> int:
        mm = kwargs.get(key)
        return int(round(mm * 100)) if mm is not None else int(cur)

    return cast(
        "tuple[int, int, int, int]",
        tuple(_edge(k, c) for k, c in zip(_CROP_KEYS, current)),
    )


class ImageSetProperties(ToolWriterImageBase):
    """Resize, reposition, crop, or update caption/alt-text for an image."""

    name: str | None = "image_set_properties"
    description: str = "Resize, reposition, crop, or update caption/alt-text for an image. Crop trims the given millimetres off each edge (crop_*_mm); only the edges you pass change."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the image (from image_list)."},
            "width_mm": {"type": "number", "description": "New width in millimetres (> 0)."},
            "height_mm": {"type": "number", "description": "New height in millimetres (> 0)."},
            "title": {"type": "string", "description": "Image title (tooltip text)."},
            "description": {"type": "string", "description": "Image alternative text (alt-text)."},
            "anchor_type": {
                "type": "integer",
                "enum": [0, 1, 2, 3, 4],
                "description": "Anchor type: 0=AT_PARAGRAPH, 1=AS_CHARACTER, 2=AT_PAGE, 3=AT_FRAME, 4=AT_CHARACTER.",
            },
            "hori_orient": {"type": "string", "description": "Horizontal position: 'left', 'center', or 'right'. (A raw UNO HoriOrientation integer is also accepted.)"},
            "vert_orient": {"type": "string", "description": "Vertical position: 'top', 'center', or 'bottom'. (A raw UNO VertOrientation integer is also accepted.)"},
            "crop_top_mm": {"type": "number", "description": "Millimetres to crop off the TOP edge (0 = no crop). Only edges you pass change."},
            "crop_bottom_mm": {"type": "number", "description": "Millimetres to crop off the BOTTOM edge."},
            "crop_left_mm": {"type": "number", "description": "Millimetres to crop off the LEFT edge."},
            "crop_right_mm": {"type": "number", "description": "Millimetres to crop off the RIGHT edge."},
            "sheet_index": {"type": "integer", "description": "Optional 0-based sheet index on Calc."},
        },
        "required": ["name"],
    }

    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        image_name = kwargs["name"]
        if not image_name:
            return self._tool_error("name is required.", code="MISSING_PARAMETER", parameter="name")

        dim_err = _validate_dimensions(kwargs)
        if dim_err is not None:
            return dim_err

        anchor_type = kwargs.get("anchor_type")

        for crop_key in _CROP_KEYS:
            crop_val = kwargs.get(crop_key)
            if crop_val is not None and crop_val < 0:
                return self._tool_error(f"{crop_key} must be 0 or greater.", code="INVALID_PARAM", parameter=crop_key)

        sheet_index = kwargs.get("sheet_index")
        graphic, resolve_err = _resolve_graphic(ctx, image_name, sheet_index=sheet_index)
        if resolve_err is not None:
            return resolve_err

        # Orientation accepts friendly names ('left'/'center'/'right', 'top'/'center'/'bottom') or
        # raw UNO ints (back-compat), resolved via the build's own constants. Resolve before any write.
        resolved_orient: dict[str, int] = {}
        for param, kind, prop in (("hori_orient", "hori", "HoriOrient"), ("vert_orient", "vert", "VertOrient")):
            val = kwargs.get(param)
            if val is not None:
                resolved, err = _resolve_orient(val, kind)
                if err:
                    return self._tool_error(err, code="INVALID_PARAM", parameter=param)
                assert resolved is not None
                resolved_orient[prop] = resolved

        # Validate property support before mutating
        width_mm = kwargs.get("width_mm")
        height_mm = kwargs.get("height_mm")
        if width_mm is not None or height_mm is not None:
            has_size = visual_helpers.has_uno_property(graphic, "Size") or callable(getattr(graphic, "setSize", None))
            if not has_size:
                return self._tool_error("Graphic does not support setting size.", code="UNSUPPORTED_DOC_TYPE")

        has_crop = any(kwargs.get(k) is not None for k in _CROP_KEYS)
        for prop, requested in (
            ("AnchorType", anchor_type is not None),
            ("HoriOrient", "HoriOrient" in resolved_orient),
            ("VertOrient", "VertOrient" in resolved_orient),
            ("GraphicCrop", has_crop),
            ("Title", kwargs.get("title") is not None),
            ("Description", kwargs.get("description") is not None),
        ):
            if requested and not visual_helpers.has_uno_property(graphic, prop):
                return self._tool_error("Graphic does not support %s." % prop, code="UNSUPPORTED_DOC_TYPE")

        alignment: tuple[Any, str] | None = None
        if "HoriOrient" in resolved_orient:
            checked = inline_alignment(graphic, anchor_type, resolved_orient["HoriOrient"])
            if isinstance(checked, dict):
                return checked
            alignment = checked
        message: dict[str, str] = {}

        new_size = None
        if width_mm is not None or height_mm is not None:
            current = graphic.getSize()
            curr_w, curr_h = current.Width, current.Height

            new_size = Size()
            new_size.Width = max(1, visual_helpers.mm_to_unit(width_mm)) if width_mm is not None else curr_w
            new_size.Height = max(1, visual_helpers.mm_to_unit(height_mm)) if height_mm is not None else curr_h

        updated = []

        def _mutate() -> dict[str, Any] | None:
            try:
                if new_size is not None:
                    if visual_helpers.safe_set_property(graphic, "Size", new_size) or visual_helpers.safe_try_method(graphic, "setSize", new_size):
                        updated.append("size")
                    else:
                        return self._tool_error("Failed to set image size.", code="SET_SIZE_FAILED")

                title = kwargs.get("title")
                if title is not None:
                    graphic.setPropertyValue("Title", title)
                    updated.append("title")

                # Description (alt-text)
                description = kwargs.get("description")
                if description is not None:
                    graphic.setPropertyValue("Description", description)
                    updated.append("description")

                if anchor_type is not None:
                    graphic.setPropertyValue("AnchorType", text_content_anchor(anchor_type))
                    updated.append("anchor_type")

                if alignment is not None:
                    message["message"] = align_paragraph(alignment)
                    updated.append("paragraph_alignment")
                elif "HoriOrient" in resolved_orient:
                    graphic.setPropertyValue("HoriOrient", resolved_orient["HoriOrient"])
                    updated.append("hori_orient")

                if "VertOrient" in resolved_orient:
                    graphic.setPropertyValue("VertOrient", resolved_orient["VertOrient"])
                    updated.append("vert_orient")

                # Crop: trim mm off each edge via the GraphicCrop struct. Preserve edges the caller didn't pass.
                if has_crop:
                    try:
                        cc = graphic.getPropertyValue("GraphicCrop")
                        cur = (cc.Top, cc.Bottom, cc.Left, cc.Right)
                    except Exception as exc:
                        reraise_if_disposed(exc)
                        cur = (0, 0, 0, 0)
                    top, bottom, left, right = _resolve_crop_edges(kwargs, cur)
                    crop = GraphicCrop()
                    crop.Top = top
                    crop.Bottom = bottom
                    crop.Left = left
                    crop.Right = right
                    graphic.setPropertyValue("GraphicCrop", crop)
                    updated.append("crop")
            except Exception as exc:
                reraise_if_disposed(exc)
                return self._tool_error(str(exc), code="SET_PROPERTIES_FAILED")
            return None

        title_text = _("WriterAgent: Set image properties")
        targets = [(graphic, image_tools.picture_undo_names(ctx.doc, graphic, new_graphic=False), image_tools.picture_undo_target(ctx.doc, graphic, image_name))]
        mutation_err = commit_or_rollback_mutation(
            ctx.doc,
            title_text,
            partial(edit_with_property_undo, ctx.doc, title_text, targets, _mutate),
            "this image property change",
            "Failed to set image properties; the change was rolled back",
        )
        if mutation_err is not None:
            return mutation_err

        return {"status": "ok", "image_name": image_name, "updated": updated, **message}


# ------------------------------------------------------------------
# ImageCropAndHighlight
# ------------------------------------------------------------------


_BOX_SCHEMA: dict[str, Any] = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}


class ImageCropAndHighlight(ToolWriterImageBase):
    """Cut an image down to a region and mark passages on it, in the picture's own pixels.

    The why and the how live in :mod:`image_mark`."""

    name: str | None = "image_crop_and_highlight"
    description: str = (
        "Cut an image down to a region and/or mark passages on it (highlighter, red box, underline) "
        "with boxes in the picture's OWN pixels: [x, y, width, height] from its top-left corner, "
        "inside width_px x height_px from image_get_info. If you only see a scaled copy, pass "
        "units='percent' (0-100 of the picture's width/height). crop_box and every highlight box use "
        "the same frame: the picture as it is now. The result is baked into the picture: the cut-away "
        "part is removed from the file and marks cannot drift. Afterwards the picture IS the region "
        "(new width_px/height_px). Without crop_box or width_mm the frame keeps its size unless a "
        "negative crop padded it; "
        "otherwise it keeps its width (or width_mm) and scales height by the region's shape "
        "and any existing stretch. Give the image name and new size in your summary so the caller can view the result."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the image (from image_list)."},
            "crop_box": {**_BOX_SCHEMA, "description": "Region to keep, [x, y, width, height]. Omit to keep the picture as shown (an existing crop stays)."},
            "highlights": {
                "type": "array",
                "description": "Marks to draw.",
                "items": {
                    "type": "object",
                    "properties": {
                        "box": {**_BOX_SCHEMA, "description": "Area to mark, [x, y, width, height], same frame as crop_box."},
                        "style": enum_param(
                            list(image_mark.STYLES),
                            "highlight = translucent yellow over the text (default); box = red outline around it; underline = red line under it.",
                        ),
                        "color": visual_helpers.color_param("Optional '#RRGGBB' or color name instead of the style's color."),
                    },
                    "required": ["box"],
                },
            },
            "units": enum_param(["px", "percent"], "Units of every box.", default="px"),
            "width_mm": {"type": "number", "description": "Display width in millimetres (default: keep the current width)."},
            "sheet_index": {"type": "integer", "description": "Optional 0-based sheet index on Calc."},
        },
        "required": ["name"],
    }

    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        image_name = kwargs["name"]
        sheet_index = kwargs.get("sheet_index")
        obj, err = _resolve_graphic(ctx, image_name, sheet_index=sheet_index)
        if err is not None:
            return err
        crop_box = kwargs.get("crop_box")
        highlights = kwargs.get("highlights") or []
        if crop_box is None and not highlights:
            return self._tool_error("Pass crop_box and/or highlights.", code="MISSING_PARAMETER", parameter="crop_box")
        source = visual_helpers.graphic_from_object(obj)
        if source is None:
            return self._tool_error("Image '%s' has no picture data to mark." % image_name, code="IMAGE_NOT_FOUND", image_name=image_name)

        units = kwargs["units"]
        width_px: int | None = None
        height_px: int | None = None

        def _invalid_param_error(msg: str) -> dict[str, Any]:
            extra: dict[str, Any] = {}
            if width_px is not None:
                extra["width_px"] = width_px
            if height_px is not None:
                extra["height_px"] = height_px
            return self._tool_error(msg, code="INVALID_PARAM", **extra)

        crop = visual_helpers.safe_get_property(obj, "GraphicCrop")
        actual_size = visual_helpers.safe_get_property(obj, "ActualSize")
        try:
            width_px, height_px = visual_helpers.pixel_size(source)
            try:
                if image_mark.has_positive_crop(crop):
                    mirror_h, mirror_v = image_tools.writer_mirror_axes(ctx.doc, obj)
                else:
                    mirror_h = mirror_v = False
                visible: image_mark.Box | None = image_mark.visible_region(
                    crop, actual_size, source, mirror_h=mirror_h, mirror_v=mirror_v
                )
            except ValueError:
                if crop_box is None:
                    raise
                # Existing crop may be unmeasurable on a picture with no ActualSize/Size100thMM;
                # fall back to the region's own aspect instead of failing after crop_box was passed.
                visible = None
            if crop_box is not None:
                region = image_mark.to_pixel_box(crop_box, units, width_px, height_px)
            else:
                assert visible is not None
                region = visible
            marks = image_mark.parse_marks(highlights, units, width_px, height_px, region)
        except ValueError as e:
            return _invalid_param_error(str(e))

        size = obj.getSize()
        old_w, old_h = int(size.Width), int(size.Height)
        width_mm = kwargs.get("width_mm")
        if width_mm is not None:
            width_100mm = int(round(width_mm * 100))
            if width_100mm < 1:
                return self._tool_error("width_mm must be greater than 0.", code="INVALID_PARAM", parameter="width_mm")
        else:
            width_100mm = old_w
        region_w, region_h = region[2], region[3]
        shown = image_mark.shown_size((old_w, old_h), crop, actual_size, source)
        height_100mm = image_mark.display_height(width_100mm, region, shown, visible)
        # Bake failures propagate. The picture is not written until bake returns.
        # execute_safe logs once and maps the error, including disposal.
        try:
            baked = image_mark.bake(ctx.ctx, source, region, marks, image_mark.stroke_px(region_w, width_100mm / 100.0))
        except ValueError as e:
            return _invalid_param_error(str(e))

        def _mutate() -> dict[str, Any] | None:
            saved_flips = [
                (prop, bool(visual_helpers.safe_get_property(obj, prop, False)))
                for prop in image_tools.MIRROR_PROPS
                if visual_helpers.has_uno_property(obj, prop)
            ]
            obj.setPropertyValue("Graphic", baked)
            # ReRead resets the mirror attribute (sw/source/core/doc/DocumentContentOperationsManager.cxx:3333-3336).
            for prop, value in saved_flips:
                if value and not visual_helpers.safe_set_property(obj, prop, value):
                    return self._tool_error("Failed to restore image flip.", code="SET_FLIP_FAILED")
            # The old crop referred to the old picture; the region is already cut out of the new one.
            if visual_helpers.has_uno_property(obj, "GraphicCrop"):
                if not visual_helpers.safe_set_property(obj, "GraphicCrop", GraphicCrop()):
                    return self._tool_error("Failed to reset image crop.", code="SET_CROP_FAILED")
            new_size = Size(width_100mm, height_100mm)
            if not (visual_helpers.safe_set_property(obj, "Size", new_size) or visual_helpers.safe_try_method(obj, "setSize", new_size)):
                return self._tool_error("Failed to set image size.", code="SET_SIZE_FAILED")
            return None

        title_text = _("WriterAgent: Crop and highlight image")
        targets = [(obj, image_tools.picture_undo_names(ctx.doc, obj, new_graphic=True), image_tools.picture_undo_target(ctx.doc, obj, image_name))]
        err = commit_or_rollback_mutation(
            ctx.doc,
            title_text,
            partial(edit_with_property_undo, ctx.doc, title_text, targets, _mutate),
            "this image crop and highlight",
            "Failed to crop or highlight image; the change was rolled back",
        )
        if err is not None:
            return err
        result: dict[str, Any] = {
            "status": "ok",
            "image_name": image_name,
            "width_px": region_w,
            "height_px": region_h,
            "width_mm": width_100mm / 100.0,
            "height_mm": height_100mm / 100.0,
            "highlights": len(marks),
        }
        _flag_untracked_replace(result, ctx.doc)
        return result


# ------------------------------------------------------------------
# ImageDownload
# ------------------------------------------------------------------


class ImageDownload(ToolWriterImageBase):
    """Download an image from URL to local cache."""

    name: str | None = "image_download"
    # Only fills the local image cache, so MCP does not hold the document gate or refuse it on a read-only target.
    is_mutation: bool | None = False
    description: str = "Download an image from URL to local cache. Returns local path for image_insert/image_replace."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL of the image to download."},
            "force": {"type": "boolean", "default": False, "description": "Force re-download even if cached."},
        },
        "required": ["url"],
    }

    def is_async(self) -> bool:
        """HTTP runs on the tool worker. This tool does not touch the document."""
        return True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        url = kwargs["url"]
        force = kwargs["force"]
        cancel = ctx.send_cancellation

        dl_result = _download_for_tool(url, force=force, cancel=cancel)
        if isinstance(dl_result, dict):
            return dl_result
        return {"status": "ok", "local_path": dl_result, "url": url}


# ------------------------------------------------------------------
# ImageInsert
# ------------------------------------------------------------------


def _is_url(path: str) -> bool:
    return path.startswith("http://") or path.startswith("https://")


def _local_image_path(path: str, cancel: SendCancellation | None = None) -> str | dict[str, Any]:
    if _is_url(path):
        dl_result = _download_for_tool(path, cancel=cancel)
        if isinstance(dl_result, dict):
            return dl_result
        path = dl_result
    if not os.path.isfile(path):
        return make_tool_error(f"File not found: {path}", code="FILE_NOT_FOUND", path=path)
    return path


class ImageInsert(ToolWriterImageBase):
    """Insert an image from local path or URL into the document."""

    name: str | None = "image_insert"
    description: str = (
        "Insert an image from local path or URL into the document. URLs are auto-downloaded first. "
        "Omitted dimensions preserve aspect ratio with the longer edge sized to 80 mm; "
        "specifying one dimension scales the other proportionally; specifying both sets both. "
        "For Writer letterheads, pass target='header' or 'footer' (optionally style) to insert "
        "into the page header/footer with auto-height so the logo does not overlap the body. "
        "A different-first-page letterhead logo needs the header (or footer) on and "
        "first_is_shared=false set together via the page domain first so HeaderTextFirst "
        "is its own text object, then target='header_first' (or footer_first) — otherwise "
        "the insert is refused. "
        "On Draw/Impress, optional page and x_mm/y_mm place the image; omitted x/y centers it. "
        "On Calc, page selects the sheet; the image is anchored to the top-left cell of the selection (A1 of another sheet) and moves with that cell; x_mm and y_mm are ignored. "
        "Sizes and positions are millimetres (not 1/100 mm)."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": ("Local file path or URL of the image to insert.")},
            "locator": {"type": "string", "description": ("Unified locator for insertion point (e.g. 'bookmark:NAME', 'heading_text:Title').")},
            "paragraph": {"type": "integer", "description": "Paragraph index for insertion point."},
            "page": page_index_param("Draw/Impress; on Calc it selects the sheet instead. The active page or sheet if omitted."),
            "x_mm": {"type": "number", "description": "Draw/Impress: X position in millimetres (default: centered). Ignored on Calc."},
            "y_mm": {"type": "number", "description": "Draw/Impress: Y position in millimetres (default: centered). Ignored on Calc."},
            "width_mm": {"type": "number", "description": "Width in millimetres (must be positive; omitted derives from aspect ratio)."},
            "height_mm": {"type": "number", "description": "Height in millimetres (must be positive; omitted derives from aspect ratio)."},
            "target": enum_param(
                ["body", "header", "footer", "header_first", "footer_first"],
                (
                    "Writer insertion target. header/footer write the shared "
                    "page-style region. header_first/footer_first write the first-page letterhead "
                    "(set the header or footer on and first_is_shared=false together via the "
                    "page domain first, or the insert is refused)."
                ),
                default="body",
            ),
            "style": {
                "type": "string",
                "description": (
                    "Page style for header/footer target. "
                    + OMITTED_PAGE_STYLE_DESCRIPTION
                ),
            },
            "auto_height": {
                "type": "boolean",
                "default": True,
                "description": (
                    "When target is a header/footer region, grow the region with the image "
                    "so a taller logo does not overlap the body. "
                    "Set false to keep a fixed header/footer height."
                ),
            },
        },
        "required": ["path"],
    }

    is_mutation: bool | None = True

    def is_async(self) -> bool:
        """URL fetch runs on the tool worker. The insert is marshalled to the main thread."""
        return True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        image_path = kwargs["path"]

        width_mm_val = kwargs.get("width_mm")
        height_mm_val = kwargs.get("height_mm")
        dim_err = _validate_dimensions(kwargs)
        if dim_err is not None:
            return dim_err

        locator = kwargs.get("locator")
        paragraph_index = kwargs.get("paragraph")
        target = kwargs["target"]
        style_name = kwargs.get("style")

        # Capture before a slow URL download so a mid-download caret move does not move the insert.
        pinned_cursor = None
        if target == "body" and locator is None and paragraph_index is None and _is_url(image_path):
            pinned_cursor = main.run(_pinned_writer_cursor, ctx)

        cancel = ctx.send_cancellation
        local_path = _local_image_path(image_path, cancel)
        if isinstance(local_path, dict):
            return local_path
        image_path = local_path

        def _place() -> dict[str, Any]:
            with track_tool_undo(ctx.doc):
                return _place_body()

        def _place_body() -> dict[str, Any]:
            nonlocal paragraph_index
            doc = ctx.doc
            doc_type = visual_helpers.get_visual_doc_type(doc)

            if width_mm_val is not None and height_mm_val is not None:
                width_mm = float(width_mm_val)
                height_mm = float(height_mm_val)
            else:
                px_w, px_h = image_tools.graphic_pixel_size_from_path(ctx.ctx, image_path)
                if px_w is not None and px_h is not None and px_w > 0 and px_h > 0:
                    w = float(width_mm_val) if width_mm_val is not None else None
                    h = float(height_mm_val) if height_mm_val is not None else None
                    if w is None and h is None:
                        if px_w >= px_h:
                            w = 80.0
                        else:
                            h = 80.0
                    width_mm, height_mm = _fill_missing_dimension(w, h, px_w, px_h, ndigits=2)
                else:
                    given = width_mm_val if width_mm_val is not None else height_mm_val
                    side = 80.0 if given is None else float(given)
                    width_mm = height_mm = side

            if target in ("header", "footer", "header_first", "footer_first"):
                if not visual_helpers.is_writer_like(doc_type):
                    return self._tool_error(
                        "target='%s' is only supported for Writer documents." % target,
                        code="UNSUPPORTED_DOC_TYPE",
                    )
                # Disposal propagates to execute_safe; other failures are reported here
                # because a page-style write may already have emptied the undo stack.
                undo_before = undo_titles(doc)
                try:
                    placed, recorded = record_write(
                        doc,
                        ctx.ctx,
                        lambda: insert_image_into_header_footer(
                            doc,
                            image_path,
                            target,
                            width_mm=width_mm,
                            height_mm=height_mm,
                            style_name=style_name,
                            auto_height=kwargs["auto_height"],
                            ctx=ctx.ctx,
                        ),
                    )
                except Exception as e:
                    reraise_if_disposed(e)
                    log.exception("image_insert: failed to insert image into %s", target)
                    return page_style_error(e, f"Error inserting image into {target}", doc, undo_before)
                graphic = placed["graphic"]
                image_name = graphic.getName()
                result: dict[str, Any] = {
                    "status": "ok",
                    "image_name": image_name,
                    "width_mm": width_mm,
                    "height_mm": height_mm,
                    "target": target,
                    "style_name": placed["style_name"],
                    "auto_height": placed["auto_height"],
                }
                if placed["layout_changed"]:
                    flag_style_unreviewed(result, doc)
                flag_page_style_undo_cleared(result, doc, undo_before, cleared=placed["undo_cleared"])
                if recorded:
                    flag_tracked(result)
                attach_unused_page_style_note(doc, placed["style_name"], result)
                return result

            if (locator is not None or paragraph_index is not None) and not visual_helpers.is_writer_like(doc_type):
                return self._tool_error(
                    "locator and paragraph parameters are only supported for Writer documents.",
                    code="UNSUPPORTED_DOC_TYPE",
                )

            text_cursor = None
            doc_svc = ctx.services.document
            if locator is not None and paragraph_index is None:
                resolved = doc_svc.resolve_locator(doc, locator)
                paragraph_index = resolved.get("para_index")

            if paragraph_index is not None:
                target_para = doc_svc.find_paragraph_element(doc, paragraph_index)
                if target_para is None:
                    return self._tool_error(f"Paragraph {paragraph_index} not found.", code="PARAGRAPH_NOT_FOUND", paragraph_index=paragraph_index)
                text_cursor = doc.getText().createTextCursorByRange(target_para.getEnd())
            else:
                text_cursor = _live_or_none_cursor(pinned_cursor) if pinned_cursor is not None else _pinned_writer_cursor(ctx)

            try:
                graphic, recorded = record_write(
                    doc,
                    ctx.ctx,
                    lambda: insert_image_at_locator(
                        ctx.ctx,
                        doc,
                        image_path,
                        width_mm=width_mm,
                        height_mm=height_mm,
                        text_cursor=text_cursor,
                        page_index=kwargs.get("page"),
                        x_mm=kwargs.get("x_mm"),
                        y_mm=kwargs.get("y_mm"),
                    ),
                )
            except IndexError as exc:
                return self._tool_error(str(exc), code="INVALID_PARAM", parameter="page")

            image_name = graphic.getName()
            result = {"status": "ok", "image_name": image_name, "width_mm": width_mm, "height_mm": height_mm}
            if recorded:
                flag_tracked(result)
            return result

        return main.run(_place, timeout=_DOCUMENT_MARSHAL_TIMEOUT_SEC, bound_scope=None)


# ------------------------------------------------------------------
# ImageDelete
# ------------------------------------------------------------------


class ImageDelete(ToolWriterImageBase):
    """Delete an image from the document."""

    name: str | None = "image_delete"
    description: str = (
        "Delete an image from the document. Removes the graphic object; "
        "any frame added around it by the image-frame setting is a separate object. "
        "When several objects share the name, the error lists their draw-page indexes; "
        "report those indexes in your answer so the duplicate can be renamed or deleted."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the image to delete (from image_list)."},
            "sheet_index": {"type": "integer", "description": "Optional 0-based sheet index on Calc."},
        },
        "required": ["name"],
    }

    is_mutation: bool | None = True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        image_name = kwargs["name"]
        sheet_index = kwargs.get("sheet_index")

        graphic, err = _resolve_graphic(ctx, image_name, sheet_index=sheet_index)
        if err is not None:
            return err

        try:
            # delete_graphic reports whether the delete was tracked; the session's own flag is not used for deletes.
            tracked, _recording = record_write(
                ctx.doc,
                ctx.ctx,
                lambda: visual_helpers.delete_graphic(ctx.ctx, ctx.doc, graphic),
            )
        except ToolExecutionError as exc:
            if exc.code == "IMAGE_NOT_FOUND":
                return _image_not_found(image_name)
            return self._tool_error(str(exc), code=exc.code, image_name=image_name)

        res: dict[str, Any] = {"status": "ok", "deleted": image_name}
        if tracked:
            res["message"] = visual_helpers.TRACKED_IMAGE_DELETE_MESSAGE
            flag_tracked(res)
        return res


# ------------------------------------------------------------------
# ImageReplace
# ------------------------------------------------------------------


class ImageReplace(ToolWriterImageBase):
    """Replace an image's source file keeping position and frame."""

    name: str | None = "image_replace"
    description: str = "Replace an image's source file, keeping the same object, position, and frame. The new file is embedded. If only width_mm or only height_mm is set, the other side scales to keep the current aspect ratio. Setting both uses both sizes."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the image to replace (from image_list)."},
            "path": {"type": "string", "description": "Local file path or URL of the replacement image."},
            "width_mm": {"type": "number", "description": "New width in millimetres. If height_mm is omitted, height scales to keep the current aspect ratio."},
            "height_mm": {"type": "number", "description": "New height in millimetres. If width_mm is omitted, width scales to keep the current aspect ratio."},
            "sheet_index": {"type": "integer", "description": "Optional 0-based sheet index on Calc."},
        },
        "required": ["name", "path"],
    }

    is_mutation: bool | None = True

    def is_async(self) -> bool:
        """URL fetch runs on the tool worker. Document reads and the replace run on the main thread."""
        return True

    def execute(self, ctx: Any, **kwargs: Any) -> dict[str, Any]:
        image_name = kwargs["name"]
        new_image_path = kwargs["path"]
        sheet_index = kwargs.get("sheet_index")

        dim_err = _validate_dimensions(kwargs)
        if dim_err is not None:
            return dim_err

        if _is_url(new_image_path):
            # Existence is UNO. Do not hold the graphic proxy across the download.
            def _probe() -> Any:
                return _resolve_graphic(ctx, image_name, sheet_index=sheet_index)[1]

            err = main.run(_probe, timeout=60.0)
            if err is not None:
                return err
            local_path = _local_image_path(new_image_path, ctx.send_cancellation)
            if isinstance(local_path, dict):
                return local_path
            new_image_path = local_path

        def _apply() -> dict[str, Any]:
            with track_tool_undo(ctx.doc):
                return _apply_body()

        def _apply_body() -> dict[str, Any]:
            graphic, err = _resolve_graphic(ctx, image_name, sheet_index=sheet_index)
            if err is not None:
                return err
            if not os.path.isfile(new_image_path):
                return self._tool_error(f"File not found: {new_image_path}", code="FILE_NOT_FOUND", path=new_image_path)

            width_mm = kwargs.get("width_mm")
            height_mm = kwargs.get("height_mm")
            width_units = height_units = None
            if width_mm is not None or height_mm is not None:
                # Same as image_set_properties: a size-read failure must not become
                # SIZE_UNAVAILABLE. execute_safe reports it before the replace.
                current = graphic.getSize()
                current_width, current_height = current.Width, current.Height
                width_units, height_units = _replacement_size_units(current_width, current_height, width_mm, height_mm)

            if not replace_graphic_source(ctx.ctx, ctx.doc, graphic, new_image_path, width_units=width_units, height_units=height_units):
                return self._tool_error("Failed to replace image.", code="REPLACE_FAILED", image_name=image_name)
            res: dict[str, Any] = {"status": "ok", "image_name": image_name}
            _flag_untracked_replace(res, ctx.doc)
            return res

        return main.run(_apply, timeout=_DOCUMENT_MARSHAL_TIMEOUT_SEC, bound_scope=None)


# ------------------------------------------------------------------
# Download cache
# ------------------------------------------------------------------


IMAGE_CACHE_MAX_AGE_SECONDS = 24 * 3600
IMAGE_CACHE_MAX_BYTES = 256 * 1024 * 1024


def _unlink_stale_partials(cache_dir: str) -> None:
    now = time.time()
    cutoff_age = max(600, get_config("request_timeout") + 30)
    try:
        for entry in os.scandir(cache_dir):
            if entry.is_file() and entry.name.endswith(".partial"):
                try:
                    st = entry.stat()
                    if now - st.st_mtime > cutoff_age:
                        os.unlink(entry.path)
                except OSError:
                    pass
    except OSError:
        pass


def _prune_image_cache(cache_dir: str, keep_path: str) -> None:
    _unlink_stale_partials(cache_dir)
    now = time.time()
    keep_real = os.path.realpath(keep_path)
    keep_base = os.path.basename(keep_path).split(".")[0]
    entries: list[tuple[float, int, str]] = []
    total_size = 0
    try:
        for entry in os.scandir(cache_dir):
            if not entry.is_file() or entry.name.endswith(".partial"):
                continue
            real = os.path.realpath(entry.path)
            if real == keep_real:
                continue
            if entry.name.split(".")[0] == keep_base:
                try:
                    os.unlink(entry.path)
                except OSError:
                    pass
                continue
            try:
                st = entry.stat()
                if now - st.st_mtime > IMAGE_CACHE_MAX_AGE_SECONDS:
                    os.unlink(entry.path)
                else:
                    entries.append((st.st_mtime, st.st_size, entry.path))
                    total_size += st.st_size
            except OSError:
                pass
    except OSError:
        return

    try:
        total_size += os.path.getsize(keep_path)
    except OSError:
        pass

    if total_size > IMAGE_CACHE_MAX_BYTES:
        entries.sort(key=lambda x: x[0])
        for item in entries:
            if total_size <= IMAGE_CACHE_MAX_BYTES:
                break
            size, path = item[1], item[2]
            try:
                os.unlink(path)
                total_size -= size
            except OSError:
                pass


def _download_image_to_cache(
    url: str,
    force: bool = False,
    cancel: SendCancellation | None = None,
) -> str:
    """Download an image URL to the local cache directory.

    Returns the local file path. Uses a URL-based hash for caching.
    The http/https scheme check, TLS verification, retries, Stop, Content-Type
    filtering, magic-byte sniffing, and the byte cap live in ``fetch_image_url``
    and the shared HTTP transport. The download is written to a temporary
    partial file and atomically renamed into place so a crash or abort never
    leaves a truncated file that looks like a cache hit.
    """
    cache_dir = image_tools.image_cache_dir()
    os.makedirs(cache_dir, exist_ok=True)
    _unlink_stale_partials(cache_dir)

    url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]

    if not force:
        now = time.time()
        try:
            for entry in os.scandir(cache_dir):
                if entry.is_file() and not entry.name.endswith(".partial"):
                    name_base = entry.name.split(".")[0]
                    if name_base == url_hash:
                        try:
                            if now - entry.stat().st_mtime <= IMAGE_CACHE_MAX_AGE_SECONDS:
                                log.debug("image_download: cache hit %s -> %s", url, entry.path)
                                return entry.path
                        except OSError:
                            pass
        except OSError:
            pass

    log.info("image_download: downloading %s (hash %s)", url, url_hash)

    body, suffix = fetch_image_url(url, cancel=cancel)
    local_path = os.path.join(cache_dir, url_hash + suffix)

    fd, partial_path = tempfile.mkstemp(dir=cache_dir, prefix="img-", suffix=".partial")
    replaced = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
        os.replace(partial_path, local_path)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(partial_path)
            except OSError:
                pass

    _prune_image_cache(cache_dir, local_path)
    return local_path
