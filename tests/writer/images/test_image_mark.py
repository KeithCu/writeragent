# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for image_mark's pure helpers (no LibreOffice required). Baking itself was checked live."""
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.images import image_mark


@pytest.fixture(autouse=True)
def _stub_drawing_modules(monkeypatch):
    for mod_name in (
        "com.sun.star.drawing",
        "com.sun.star.drawing.FillStyle",
        "com.sun.star.drawing.LineStyle",
    ):
        if mod_name not in sys.modules:
            m = ModuleType(mod_name)
            m.NONE = 0
            monkeypatch.setitem(sys.modules, mod_name, m)


def _graphic(px=(2000, 1000), hmm=(52917, 26458)):
    props = {"SizePixel": SimpleNamespace(Width=px[0], Height=px[1]), "Size100thMM": SimpleNamespace(Width=hmm[0], Height=hmm[1])}
    return SimpleNamespace(getPropertyValue=props.__getitem__)


def test_graphic_pixel_size():
    from plugin.doc import visual_helpers

    assert visual_helpers.graphic_pixel_size(_graphic()) == (2000, 1000)
    assert visual_helpers.graphic_pixel_size(_graphic(px=(0, 0), hmm=(2540, 5080))) == (96, 192)
    assert visual_helpers.graphic_pixel_size(None) == (None, None)


def test_to_pixel_box_px_and_percent():
    assert image_mark.to_pixel_box([10, 20, 300, 40], "px", 2000, 1000) == (10, 20, 300, 40)
    assert image_mark.to_pixel_box([10, 20, 50, 5], "percent", 2000, 1000) == (200, 200, 1000, 50)


def test_to_pixel_box_clips_to_picture():
    assert image_mark.to_pixel_box([-50, 900, 300, 400], "px", 2000, 1000) == (0, 900, 250, 100)


@pytest.mark.parametrize("box", [[1, 2, 3], "0,0,10,10", [0, 0, True, 5], None])
def test_to_pixel_box_rejects_malformed(box):
    with pytest.raises(ValueError, match="x, y, width, height"):
        image_mark.to_pixel_box(box, "px", 2000, 1000)


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("slot", [0, 1, 2, 3])
def test_to_pixel_box_rejects_non_finite(bad_val, slot):
    box = [0, 0, 10, 10]
    box[slot] = bad_val
    with pytest.raises(ValueError, match="finite"):
        image_mark.to_pixel_box(box, "px", 2000, 1000)


def test_to_pixel_box_rejects_non_finite_percent():
    with pytest.raises(ValueError, match="finite"):
        image_mark.to_pixel_box([float("nan"), 0, 10, 10], "percent", 2000, 1000)


@pytest.mark.parametrize(
    "match, x, width, height, units",
    [
        pytest.param("outside the picture", 2100, 50, 50, "px", id="outside_picture"),
        pytest.param("units", 0, 10, 10, "mm", id="unknown_units"),
    ],
)
def test_to_pixel_box_rejects_invalid_args(match, x, width, height, units):
    with pytest.raises(ValueError, match=match):
        image_mark.to_pixel_box([x, 0, width, height], units, 2000, 1000)

def test_parse_marks_defaults_and_colors():
    marks = image_mark.parse_marks(
        [{"box": [10, 10, 100, 20]}, {"box": [10, 40, 100, 20], "style": "box", "color": "#0000ff"}],
        "px", 2000, 1000, (0, 0, 2000, 1000),
    )
    assert marks == [((10, 10, 100, 20), "highlight", 0xFFEB3B), ((10, 40, 100, 20), "box", 0x0000FF)]


def test_parse_marks_rejects_mark_outside_kept_region():
    # The agent would never see this mark: say so instead of dropping it.
    with pytest.raises(ValueError, match="outside the kept region"):
        image_mark.parse_marks([{"box": [10, 10, 50, 20]}], "px", 2000, 1000, (500, 500, 200, 100))


@pytest.mark.parametrize("item,match", [({"box": [0, 0, 5, 5], "style": "circle"}, "style"), ({"box": [0, 0, 5, 5], "color": "notacolor"}, "color"), ([0, 0, 5, 5], "object")])
def test_parse_marks_rejects_bad_items(item, match):
    with pytest.raises(ValueError, match=match):
        image_mark.parse_marks([item], "px", 2000, 1000, (0, 0, 2000, 1000))


def test_visible_region_converts_crop_to_pixels():
    # 2000 px over 52917 (1/100 mm): a 1/100 mm crop of 2646 is 100 px.
    crop = SimpleNamespace(Left=2646, Top=0, Right=5292, Bottom=-500)
    assert image_mark.visible_region(crop, None, _graphic()) == (100, 0, 1700, 1000)


def test_visible_region_measures_crop_by_writer_actual_size():
    # A JPEG without a physical size reports Size100thMM 0; Writer measured it at the screen's
    # DPI (27.6 per px on the Mac checked), so the crop must be read against ActualSize.
    jpeg = _graphic(px=(795, 1124), hmm=(0, 0))
    actual = SimpleNamespace(Width=21948, Height=31032)
    crop = SimpleNamespace(Left=1500, Top=1000, Right=6000, Bottom=22000)
    assert image_mark.visible_region(crop, actual, jpeg) == (54, 36, 524, 291)


def test_visible_region_unmeasurable_crop_asks_for_crop_box():
    jpeg = _graphic(px=(795, 1124), hmm=(0, 0))
    with pytest.raises(ValueError, match="crop_box"):
        image_mark.visible_region(SimpleNamespace(Left=1500, Top=0, Right=0, Bottom=0), None, jpeg)


def test_visible_region_without_crop_is_whole_picture():
    assert image_mark.visible_region(None, None, _graphic()) == (0, 0, 2000, 1000)
    zero = SimpleNamespace(Left=0, Top=0, Right=0, Bottom=-10)
    assert image_mark.visible_region(zero, None, _graphic(hmm=(0, 0))) == (0, 0, 2000, 1000)


@pytest.mark.parametrize(
    ("mirror_h", "mirror_v", "expected"),
    [
        (False, False, (100, 200, 1700, 800)),
        (True, False, (200, 200, 1700, 800)),
        (False, True, (100, 0, 1700, 800)),
        (True, True, (200, 0, 1700, 800)),
    ],
)
def test_visible_region_swaps_crop_edges_when_mirrored(mirror_h, mirror_v, expected):
    # 2000x1000 px over 20000x10000 (1/100 mm): 10 units/px.
    # Left=100 px, Right=200 px, Top=200 px, Bottom=-50 px (padding, clamped after swap).
    crop = SimpleNamespace(Left=1000, Top=2000, Right=2000, Bottom=-500)
    graphic = _graphic(px=(2000, 1000), hmm=(20000, 10000))
    assert image_mark.visible_region(crop, None, graphic, mirror_h=mirror_h, mirror_v=mirror_v) == expected


def test_shown_size_excludes_negative_crop_padding():
    unmeasurable = _graphic(px=(300, 200), hmm=(0, 0))
    actual = SimpleNamespace(Width=6000, Height=4000)
    # Without negative crop values, frame size is returned unchanged without measuring.
    pos_crop = SimpleNamespace(Left=100, Top=0, Right=0, Bottom=0)
    assert image_mark.shown_size((6000, 8000), pos_crop, None, unmeasurable) == (6000, 8000)
    assert image_mark.shown_size((6000, 8000), None, None, unmeasurable) == (6000, 8000)
    # Top/bottom padding of half height in a 60x80 mm frame shows the picture at 60x40 mm.
    pad_tb = SimpleNamespace(Left=0, Top=-2000, Right=0, Bottom=-2000)
    assert image_mark.shown_size((6000, 8000), pad_tb, actual, unmeasurable) == (6000.0, 4000.0)
    # Left/right padding of half width in a 120x40 mm frame shows the picture at 60x40 mm.
    pad_lr = SimpleNamespace(Left=-3000, Top=0, Right=-3000, Bottom=0)
    assert image_mark.shown_size((12000, 4000), pad_lr, actual, unmeasurable) == (6000.0, 4000.0)
    # Padding with no measurable size returns None so height falls back to region's aspect.
    assert image_mark.shown_size((6000, 8000), pad_tb, None, unmeasurable) is None
    # Degenerate crop (non-positive visible span) returns None.
    degenerate = SimpleNamespace(Left=7000, Top=-1000, Right=0, Bottom=0)
    assert image_mark.shown_size((6000, 8000), degenerate, actual, unmeasurable) is None


def test_display_height_preserves_stretch():
    # 300x200 px shown at 40x60 mm (stretch = 2.25).
    visible = (0, 0, 300, 200)
    # Full picture resized to half width (20 mm) -> half height (30 mm).
    assert image_mark.display_height(2000, visible, (4000, 6000), visible) == 3000
    # Crop half of height at same width -> half shown height (30 mm).
    assert image_mark.display_height(4000, (0, 0, 300, 100), (4000, 6000), visible) == 3000
    # Crop half of height and half width -> quarter shown height (15 mm).
    assert image_mark.display_height(2000, (0, 0, 300, 100), (4000, 6000), visible) == 1500
    # Crop half of width at same width -> double shown height (120 mm).
    assert image_mark.display_height(4000, (0, 0, 150, 200), (4000, 6000), visible) == 12000
    # Unstretched 300x200 px shown at 60x40 mm, half height cropped -> 20 mm.
    assert image_mark.display_height(6000, (0, 0, 300, 100), (6000, 4000), visible) == 2000
    # Already-cropped picture: 300x100 visible shown at 40x30 mm, cropped to 300x50 -> 15 mm.
    assert image_mark.display_height(4000, (0, 0, 300, 50), (4000, 3000), (0, 0, 300, 100)) == 1500
    # Unmeasurable existing crop (visible=None) or unmeasurable padding (shown=None) uses region's aspect.
    assert image_mark.display_height(4000, (0, 0, 300, 100), (4000, 6000), None) == 1333
    assert image_mark.display_height(6000, visible, None, visible) == 4000


def test_stroke_px_prints_about_the_same_width():
    # 1600 px shown 160 mm wide = 10 px/mm -> 0.6 mm = 6 px; never thinner than 2 px.
    assert image_mark.stroke_px(1600, 160) == 6
    assert image_mark.stroke_px(100, 160) == 2
    assert image_mark.stroke_px(100, 0) == 2


def test_mark_rectangles_move_to_region_origin():
    region = (100, 50, 800, 400)
    marks = [((150, 70, 200, 30), "highlight", 1), ((150, 70, 200, 30), "box", 2), ((150, 70, 200, 30), "underline", 3)]
    assert image_mark.mark_rectangles(marks, region, 4) == [
        ((50, 20, 200, 30), "highlight", 1),
        ((46, 16, 208, 38), "box", 2),  # stroke drawn outside the marked text
        ((50, 50, 200, 4), "underline", 3),  # right below the box
    ]


@pytest.mark.parametrize("stroke", [1, 2, 3, 4, 7])
def test_mark_rectangles_box_stroke_outside_box(stroke):
    region = (100, 50, 800, 400)
    marks = [((150, 70, 200, 30), "box", 2)]
    rects = image_mark.mark_rectangles(marks, region, stroke)
    (x0, y0, w0, h0), style, rgb = rects[0]
    # The inner edge of the stroke (drawn centred on x0, y0) must not cross into the box
    # (i.e. inner edge <= 50, so x0 + stroke / 2 <= 50)
    assert x0 + stroke / 2 <= 50
    assert y0 + stroke / 2 <= 20


def _bmp(pixels, bits=24, compression=0, top_down=False):
    """Tiny BMP: *pixels* is rows (top first) of (r, g, b)."""
    height, width, step = len(pixels), len(pixels[0]), bits // 8
    stride = (width * step + 3) & ~3
    rows = pixels if top_down else pixels[::-1]
    body = b"".join(bytes(sum(([b, g, r] + [255] * (step - 3) for r, g, b in row), [])).ljust(stride, b"\0") for row in rows)
    header = b"BM" + (54 + len(body)).to_bytes(4, "little") + bytes(4) + (54).to_bytes(4, "little")
    info = (40).to_bytes(4, "little") + width.to_bytes(4, "little", signed=True) + (-height if top_down else height).to_bytes(4, "little", signed=True)
    info += (1).to_bytes(2, "little") + bits.to_bytes(2, "little") + compression.to_bytes(4, "little") + bytes(20)
    return bytearray(header + info + body)


def _pixel(data, x, y, bits=24, top_down=False):
    width = int.from_bytes(data[18:22], "little", signed=True)
    rows = abs(int.from_bytes(data[22:26], "little", signed=True))
    step = bits // 8
    stride = (width * step + 3) & ~3
    start = 54 + (y if top_down else rows - 1 - y) * stride + x * step
    b, g, r = data[start:start + 3]
    return r, g, b


WHITE, BLACK = (255, 255, 255), (0, 0, 0)


@pytest.mark.parametrize("bits,compression,top_down", [(24, 0, False), (24, 0, True), (32, 3, False)])
def test_multiply_bmp_turns_paper_yellow_and_keeps_ink_black(bits, compression, top_down):
    data = _bmp([[WHITE, BLACK, WHITE], [WHITE, WHITE, WHITE]], bits, compression, top_down)
    image_mark.multiply_bmp(data, [((0, 0, 2, 1), "highlight", 0xFFEB3B)])
    assert _pixel(data, 0, 0, bits, top_down) == (0xFF, 0xEB, 0x3B)  # paper -> highlighter yellow
    assert _pixel(data, 1, 0, bits, top_down) == BLACK  # ink stays black
    assert _pixel(data, 2, 0, bits, top_down) == WHITE  # outside the box
    assert _pixel(data, 0, 1, bits, top_down) == WHITE  # row below untouched


def test_multiply_bmp_clips_to_picture():
    data = _bmp([[WHITE, WHITE]])
    image_mark.multiply_bmp(data, [((-5, -5, 6, 10), "highlight", 0x00FF00)])
    assert _pixel(data, 0, 0) == (0, 255, 0) and _pixel(data, 1, 0) == WHITE


def test_multiply_bmp_rejects_other_layouts():
    data = _bmp([[WHITE]], bits=24, compression=1)
    with pytest.raises(RuntimeError, match="bitmap layout"):
        image_mark.multiply_bmp(data, [((0, 0, 1, 1), "highlight", 0xFFEB3B)])


def test_multiply_bmp_rejects_missing_bitmap():
    with pytest.raises(RuntimeError, match="did not write a bitmap"):
        image_mark.multiply_bmp(bytearray(), [((0, 0, 1, 1), "highlight", 0xFFEB3B)])


def test_bake_scratch_draw_none_raises():
    ctx = MagicMock()
    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = None
    ctx.ServiceManager.createInstanceWithContext.return_value = desktop
    graphic = _graphic()
    with pytest.raises(RuntimeError, match="could not open a scratch Draw document"):
        image_mark.bake(ctx, graphic, marks=[], region=(0, 0, 100, 100), stroke=2)


def _bake_ctx(draw=None):
    ctx = MagicMock()
    desktop = MagicMock()
    desktop.loadComponentFromURL.return_value = draw
    export_filter = MagicMock()
    provider = MagicMock()

    def _create(service, _c):
        if "Desktop" in service:
            return desktop
        if "GraphicExportFilter" in service:
            return export_filter
        if "GraphicProvider" in service:
            return provider
        return MagicMock()

    ctx.ServiceManager.createInstanceWithContext.side_effect = _create
    return ctx, desktop


def test_bake_scratch_draw_close_error_does_not_hide_success():
    draw = MagicMock()
    draw.close.side_effect = RuntimeError("close failed")
    ctx, _desktop = _bake_ctx(draw)
    graphic = _graphic()
    created_files = []

    with (
        patch("uno.invoke", return_value=True),
        patch("plugin.writer.images.image_mark._load", return_value="baked_graphic"),
        patch("tempfile.mkstemp", side_effect=lambda **kw: (999, "/tmp/test_scratch_draw.png")),
        patch("os.close"),
        patch("os.remove", side_effect=lambda p: created_files.append(p)),
    ):
        result = image_mark.bake(ctx, graphic, marks=[], region=(0, 0, 100, 100), stroke=2)
    assert result == "baked_graphic"
    draw.close.assert_called_once_with(True)
    assert "/tmp/test_scratch_draw.png" in created_files


def test_bake_scratch_draw_close_error_preserves_export_failure():
    draw = MagicMock()
    draw.close.side_effect = RuntimeError("close failed")
    ctx, _desktop = _bake_ctx(draw)
    graphic = _graphic()

    with (
        patch("uno.invoke", return_value=False),
        patch("tempfile.mkstemp", return_value=(999, "/tmp/test_scratch_draw.png")),
        patch("os.close"),
        patch("os.remove"),
    ):
        with pytest.raises(RuntimeError, match="GraphicExportFilter returned false"):
            image_mark.bake(ctx, graphic, marks=[], region=(0, 0, 100, 100), stroke=2)
    draw.close.assert_called_once_with(True)


def test_bake_rejects_region_exceeding_max_pixels():
    ctx, desktop = _bake_ctx()
    graphic = _graphic(px=(10000, 10000))

    # region_w * region_h = 40_040_000 > 40_000_000
    with pytest.raises(ValueError, match="exceeds maximum bake limit"):
        image_mark.bake(ctx, graphic, marks=[], region=(0, 0, 40000, 1001), stroke=2)
    desktop.loadComponentFromURL.assert_not_called()


def test_bake_rejects_region_too_large_for_page():
    ctx, desktop = _bake_ctx()
    graphic = _graphic(px=(400000, 1000))

    # 400000 x 90 = 36_000_000 pixels (under MAX_BAKE_PIXELS), but max(rw, rh) = 400000 > _MAX_PAGE_UNITS (250000)
    with pytest.raises(ValueError, match="maximum page size"):
        image_mark.bake(ctx, graphic, marks=[], region=(0, 0, 400000, 90), stroke=2)
    desktop.loadComponentFromURL.assert_not_called()


def test_bake_lowers_page_scale_for_wide_region():
    draw = MagicMock()
    ctx, _desktop = _bake_ctx(draw)
    page = draw.getDrawPages.return_value.getByIndex.return_value
    graphic = _graphic()

    with (
        patch("uno.invoke", return_value=True),
        patch("tempfile.mkstemp", return_value=(999, "/tmp/test_wide.png")),
        patch("os.close"),
        patch("os.remove"),
        patch("plugin.writer.images.image_mark._load", return_value=MagicMock()),
    ):
        result = image_mark.bake(ctx, graphic, marks=[], region=(0, 0, 40000, 900), stroke=2)
    assert result is not None
    page.setPropertyValue.assert_any_call("Width", 240000)
    page.setPropertyValue.assert_any_call("Height", 5400)


def test_image_mark_highlights_coerced_from_strings_and_int_color():
    from plugin.framework.tool import prepare_tool_call
    from plugin.writer.images.images import ImageCropAndHighlight

    prep = prepare_tool_call(
        ImageCropAndHighlight(),
        SimpleNamespace(doc_type="writer"),
        "image_crop_and_highlight",
        {
            "name": "Image1",
            "highlights": [{"box": ["1", "2", "3", "4"], "style": "Highlights", "color": 255}],
        },
    )
    assert prep.error is None
    marks = image_mark.parse_marks(prep.kwargs["highlights"], "px", 100, 100, (0, 0, 100, 100))
    assert marks == [((1, 2, 3, 4), "highlight", 0x0000FF)]
