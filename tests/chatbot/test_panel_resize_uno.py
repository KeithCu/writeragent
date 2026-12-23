# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for ChatPanelDialog resize and layout constraints."""

from __future__ import annotations

import struct
from typing import Any

from com.sun.star.style.VerticalAlignment import MIDDLE  # ty: ignore[unresolved-import]

from plugin.chatbot.dialogs import get_optional, load_writeragent_dialog
from plugin.chatbot.panel_resize import (
    PanelResizeListener,
    compute_chat_panel_layout,
)
from plugin.framework.menu_icon_dpi import STOCK_ICON_PLAY, menu_icon_asset_url
from plugin.testing_runner import native_test


@native_test
def test_chat_panel_resize_native(ctx: Any) -> None:
    """Verify dialog layout, bounds clamping, and bottom cluster anchoring under UNO."""
    dialog = load_writeragent_dialog("ChatPanelDialog", ctx=ctx)
    assert dialog is not None, "Failed to load ChatPanelDialog"
    try:
        control_names = (
            "btn_settings",
            "btn_python",
            "btn_latex",
            "btn_search",
            "btn_hamburger",
            "backend_indicator",
            "response",
            "status",
            "query_label",
            "query",
            "send",
            "stop",
            "clear",
            "chk_voice",
            "chat_mode_selector",
            "model_label",
            "model_selector",
            "image_model_selector",
            "base_size_label",
            "base_size_input",
            "aspect_ratio_selector",
        )
        controls: dict[str, Any] = {}
        for name in control_names:
            ctrl = get_optional(dialog, name)
            if ctrl is not None:
                controls[name] = ctrl

        listener = PanelResizeListener(controls)
        listener.set_windows(None)

        initial_pos = dialog.getPosSize()
        cur_w = int(initial_pos.Width) or 320
        cur_h = int(initial_pos.Height) or 500

        test_widths = [cur_w, 240, 900]
        for w in test_widths:
            dialog.setPosSize(0, 0, w, cur_h, 15)
            listener.relayout_now(dialog, viewport_w=w)

            snapshot: dict[str, tuple[int, int, int, int]] = {}
            for name, ctrl in controls.items():
                pos = ctrl.getPosSize()
                snapshot[name] = (int(pos.X), int(pos.Y), int(pos.Width), int(pos.Height))

            layouts = compute_chat_panel_layout(w, cur_h, snapshot)

            # Assert no laid-out child's right edge passes the column
            for name, rect in layouts.items():
                assert rect.x + rect.width <= w, f"{name} right edge {rect.x + rect.width} exceeds width {w}"

            # Assert response_rich is not part of compute_chat_panel_layout's result
            assert "response_rich" not in layouts

            # Assert response height > 0
            resp = layouts.get("response")
            assert resp is not None and resp.height > 0, "Response height must be > 0"

            # Assert bottom cluster controls are still inside the window
            for b_name in ("send", "query", "status"):
                b_rect = layouts.get(b_name)
                if b_rect is not None:
                    assert b_rect.y + b_rect.height <= cur_h, f"{b_name} bottom passes window height {cur_h}"
    finally:
        dialog.dispose()


def _painted_vertical_spans(dib: bytes, split_x: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """Return ((left_min_y, left_max_y), (right_min_y, right_max_y)) of non-background pixels."""
    assert dib[:2] == b"BM"
    data_offset = struct.unpack_from("<I", dib, 10)[0]
    _hdr_size, w, height, _planes, bpp, compression = struct.unpack_from("<IiiHHI", dib, 14)
    assert bpp in (24, 32) and compression == 0, (bpp, compression)
    top_down = height < 0
    h = abs(height)
    stride = ((w * bpp + 31) // 32) * 4

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        row = y if top_down else (h - 1 - y)
        idx = data_offset + row * stride + x * (bpp // 8)
        return (dib[idx + 2], dib[idx + 1], dib[idx])

    bg = pixel(w - 1, h - 1)
    left_ys = [y for y in range(h) for x in range(min(split_x, w)) if pixel(x, y) != bg]
    right_ys = [y for y in range(h) for x in range(min(split_x, w), w) if pixel(x, y) != bg]
    assert left_ys and right_ys, f"expected painted checkbox and icon pixels ({w}x{h})"
    return (min(left_ys), max(left_ys)), (min(right_ys), max(right_ys))


def _assert_icon_centered(dialog: Any, chk_voice: Any, voice_ps: Any) -> None:
    """Render chk_voice and confirm the stock play graphic is centered vertically with the checkbox square."""
    toolkit = dialog.getPeer().getToolkit()
    dev = toolkit.createScreenCompatibleDevice(voice_ps.Width, voice_ps.Height)
    chk_voice.setGraphics(dev.createGraphics())
    chk_voice.draw(0, 0)
    dib = dev.createBitmap(0, 0, voice_ps.Width, voice_ps.Height).getDIB().value
    min_size = chk_voice.getMinimumSize()
    split_x = min_size.Width + 2
    cb_span, icon_span = _painted_vertical_spans(dib, split_x=split_x)
    cb_mid = (cb_span[0] + cb_span[1]) / 2
    icon_mid = (icon_span[0] + icon_span[1]) / 2
    graphic_px = chk_voice.getModel().Graphic.SizePixel
    diag = (
        f"voice_ps=({voice_ps.X}, {voice_ps.Y}, {voice_ps.Width}, {voice_ps.Height}) "
        f"min_size={min_size.Width}x{min_size.Height} "
        f"graphic_px={graphic_px.Width}x{graphic_px.Height} "
        f"cb_span={cb_span} split_x={split_x}"
    )
    assert icon_span[0] > 0, f"play icon must not be pinned to top edge: {icon_span} ({diag})"
    assert abs(cb_mid - icon_mid) <= 1.0, (
        f"checkbox mid {cb_mid} ({cb_span}) != icon mid {icon_mid} ({icon_span}) ({diag})"
    )


@native_test
def test_voice_checkbox_centered_and_below_status_native(ctx: Any) -> None:
    """chk_voice stays strictly below status and vertically centers the play icon with its square."""
    dialog = load_writeragent_dialog("ChatPanelDialog", ctx=ctx)
    assert dialog is not None, "Failed to load ChatPanelDialog"
    try:
        controls = {
            name: get_optional(dialog, name)
            for name in ("response", "status", "query_label", "chk_voice", "query")
        }
        chk_voice = controls["chk_voice"]
        assert chk_voice is not None

        chk_model = chk_voice.getModel()
        assert chk_model.VerticalAlign == MIDDLE
        chk_model.Label = ""
        chk_model.ImageURL = menu_icon_asset_url("", STOCK_ICON_PLAY)
        assert chk_model.VerticalAlign == MIDDLE

        listener = PanelResizeListener(controls)
        listener.set_windows(None)
        initial = dialog.getPosSize()
        listener.relayout_now(dialog, viewport_w=int(initial.Width) or 320)

        status_ps = controls["status"].getPosSize()
        voice_ps = chk_voice.getPosSize()
        query_ps = controls["query"].getPosSize()
        assert status_ps.Y + status_ps.Height < voice_ps.Y, (
            f"chk_voice top {voice_ps.Y} must sit strictly below status bottom {status_ps.Y + status_ps.Height}"
        )
        assert voice_ps.Y + voice_ps.Height <= query_ps.Y, (
            f"chk_voice bottom {voice_ps.Y + voice_ps.Height} must not overlap query top {query_ps.Y}"
        )

        _assert_icon_centered(dialog, chk_voice, voice_ps)
    finally:
        dialog.dispose()


@native_test
def test_voice_checkbox_grows_for_play_graphic_when_snapshot_short_native(ctx: Any) -> None:
    """chk_voice grows to fit its play graphic even when AppFont maps it shorter than the icon."""
    dialog = load_writeragent_dialog("ChatPanelDialog", ctx=ctx)
    assert dialog is not None, "Failed to load ChatPanelDialog"
    try:
        controls = {
            name: get_optional(dialog, name)
            for name in ("response", "status", "query_label", "chk_voice", "query")
        }
        chk_voice = controls["chk_voice"]
        query = controls["query"]
        assert chk_voice is not None and query is not None

        chk_model = chk_voice.getModel()
        chk_model.Label = ""
        chk_model.ImageURL = menu_icon_asset_url("", STOCK_ICON_PLAY)
        graphic_px = chk_model.Graphic.SizePixel
        min_size = chk_voice.getMinimumSize()

        # Reproduce a platform AppFont mapping shorter than the stock play graphic (e.g. 14px for 16px icon).
        short_h = max(1, graphic_px.Height - 2)
        v_ps = chk_voice.getPosSize()
        q_ps = query.getPosSize()
        chk_voice.setPosSize(v_ps.X, v_ps.Y, v_ps.Width, short_h, 15)
        query.setPosSize(q_ps.X, v_ps.Y + short_h + 1, q_ps.Width, q_ps.Height, 15)

        listener = PanelResizeListener(controls)
        listener.set_windows(None)
        initial = dialog.getPosSize()
        listener.relayout_now(dialog, viewport_w=int(initial.Width) or 320)

        status_ps = controls["status"].getPosSize()
        voice_ps = chk_voice.getPosSize()
        query_ps = query.getPosSize()
        expected_min_h = max(min_size.Height, graphic_px.Height + 2)
        assert voice_ps.Height >= expected_min_h, (
            f"chk_voice height {voice_ps.Height} < required {expected_min_h}"
        )
        assert status_ps.Y + status_ps.Height < voice_ps.Y
        assert voice_ps.Y + voice_ps.Height <= query_ps.Y

        _assert_icon_centered(dialog, chk_voice, voice_ps)
    finally:
        dialog.dispose()
