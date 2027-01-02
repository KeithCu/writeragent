# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for plugin.writer.image_placeholders."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# --- data-less images kept (get_content leaves the picture data out) ------------------

_FRAME = ('<div data-lo-style="Standard"><div style="float:left" class="graphic-fr1" id="Assinatura">'
          '<img style="height:1cm" alt="" src=""/></div><div style="clear:both; line-height:0;">&nbsp;</div>'
          'Pelotas.</div>')


def _graphics_doc(*names):

    model = MagicMock()
    graphics = model.getGraphicObjects.return_value
    graphics.getElementNames.return_value = names
    graphics.hasByName.side_effect = lambda name: name in names
    model.getEmbeddedObjects.return_value.getElementNames.return_value = ()
    model.getEmbeddedObjects.return_value.hasByName.return_value = False
    return model


def test_swap_image_placeholders_keeps_a_picture_inside_a_heading():
    # The export puts a <p> between the wrapper and the <img> when the picture sits in a heading;
    # the edit was refused as "an image without its data" before.
    from plugin.writer.image_placeholders import capture_placeholder_images

    content = ('<h1 data-lo-style="Heading1"><a id="a__1423bb33"><span/></a><span class="graphic-fr1" id="Image2">'
               '<p><img alt="" src=""/></p></span>AO DOUTO JUIZO</h1>')
    swapped, kept = capture_placeholder_images(_graphics_doc("Image2"), content)
    assert [k.name for k in kept] == ["Image2"]
    assert "<img" not in swapped and "<p>" not in swapped and swapped.count(kept[0].marker) == 1
    assert "AO DOUTO JUIZO</h1>" in swapped


def test_swap_image_placeholders_refuses_a_picture_it_cannot_keep():
    """Losing a signature silently is worse than failing before anything changed."""

    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.image_placeholders import capture_placeholder_images

    with pytest.raises(ToolExecutionError, match="'Assinatura'") as missing_exc:
        capture_placeholder_images(_graphics_doc(), _FRAME)
    assert missing_exc.value.code == "INVALID_PARAM"
    with pytest.raises(ToolExecutionError, match="without its data") as empty_exc:
        capture_placeholder_images(_graphics_doc(), '<p>Novo <img src=""/> texto</p>')
    assert empty_exc.value.code == "INVALID_PARAM"


@pytest.mark.parametrize("markup", [
    "<p>Novo <img src=''/> texto</p>",
    '<p>Novo <img src = ""> texto</p>',
    '<span id="Selo"><img src=\'\'/></span>',
])
def test_swap_image_placeholders_refuses_non_canonical_empty_src(markup):
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.image_placeholders import capture_placeholder_images

    with pytest.raises(ToolExecutionError, match="without its data"):
        capture_placeholder_images(_graphics_doc("Selo"), markup)


def test_swap_image_placeholders_leaves_other_content_alone():
    from plugin.writer.image_placeholders import capture_placeholder_images

    model = MagicMock()
    content = '<p>Sem imagem</p><img src="data:image/png;base64,AAAA"/>'
    assert capture_placeholder_images(model, content) == (content, [])
    model.getGraphicObjects.assert_not_called()


def test_carried_image_names_requires_src_attribute():
    from plugin.writer.image_placeholders import carried_image_names

    assert carried_image_names('<span id="SigPic"><img alt="Signature"></span>') == frozenset()
    assert carried_image_names('<span id="SigPic"><img src=""/></span>') == {"SigPic"}
    assert carried_image_names('<span id="SigPic"><img data-src="x"></span>') == frozenset()

    model = MagicMock()
    model.getGraphicObjects.return_value.getElementNames.return_value = ["Picture 1", "Pic 1", "Pic_1"]
    assert carried_image_names('<span id="Picture_1"><img src=""/></span>', model) == {"Picture 1"}
    assert carried_image_names('<span id="Pic_1"><img src=""/></span>', model) == frozenset()


def _kept(anchor="AT_PARAGRAPH"):
    from types import SimpleNamespace

    from plugin.writer.image_placeholders import _KeptImage

    return _KeptImage("waXimg0", "Assinatura", MagicMock(), MagicMock(), SimpleNamespace(value=anchor),
                      MagicMock(), {"TextWrap": 1})


def test_restore_puts_a_copy_where_the_marker_is_when_the_original_went():
    from plugin.writer import image_placeholders

    model = MagicMock()
    found = model.findFirst.return_value
    with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=True):
        image_placeholders._restore_image_placeholders(model, [_kept()])
    picture = model.createInstance.return_value
    found.getText.return_value.insertTextContent.assert_called_once_with(found, picture, True)
    picture.setPropertyValue.assert_called_with("TextWrap", 1)


def test_restore_image_placeholders_missing_marker_for_deleted_original_raises():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import image_placeholders

    model = MagicMock()
    model.findFirst.return_value = None
    kept = [_kept("AT_PARAGRAPH")]
    with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=True):
        with pytest.raises(ToolExecutionError, match="'Assinatura'"):
            image_placeholders._restore_image_placeholders(model, kept)


def test_restore_image_placeholders_missing_marker_for_kept_original_does_not_raise():
    from plugin.writer import image_placeholders

    model = MagicMock()
    model.findFirst.return_value = None
    kept = [_kept("AT_PARAGRAPH")]
    with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=False):
        image_placeholders._restore_image_placeholders(model, kept)
    model.createInstance.assert_not_called()


def test_restore_image_placeholders_missing_marker_resolves_before_mutation():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import image_placeholders

    model = MagicMock()
    found1 = MagicMock()
    model.findFirst.side_effect = [found1, None]
    kept = [_kept("AT_PARAGRAPH"), _kept("AT_PARAGRAPH")]
    with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=True):
        with pytest.raises(ToolExecutionError, match="'Assinatura'"):
            image_placeholders._restore_image_placeholders(model, kept)
    model.createInstance.assert_not_called()
    found1.setString.assert_not_called()


def test_deleted_by_the_edit():
    from types import SimpleNamespace

    from plugin.writer import image_placeholders

    gone = MagicMock()
    gone.getAnchor.side_effect = RuntimeError("disposed")
    assert image_placeholders._deleted_by_the_edit(MagicMock(), gone, "Picture 1") is True

    model = MagicMock()
    model.getPropertyValue.return_value = False  # review off: alive means still there
    assert image_placeholders._deleted_by_the_edit(model, MagicMock(), "Picture 1") is False

    # Review on: an inline picture whose anchor sits inside a pending Delete went with it.
    model = MagicMock()
    model.getPropertyValue.return_value = True
    original = MagicMock()
    original.getPropertyValue.return_value = SimpleNamespace(value="AS_CHARACTER")
    text = MagicMock()
    delete = MagicMock()
    delete.getPropertyValue.side_effect = lambda name: (
        "Delete" if name == "RedlineType" else SimpleNamespace(getText=lambda: text))
    text.compareRegionStarts.return_value = 1
    text.compareRegionEnds.return_value = 1
    model.getRedlines.return_value.hasElements.return_value = True
    model.getRedlines.return_value.getCount.return_value = 1
    enum = model.getRedlines.return_value.createEnumeration.return_value
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.side_effect = [delete]
    assert image_placeholders._deleted_by_the_edit(model, original, "Picture 1") is True


def test_deleted_by_the_edit_name_guard():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.writer import image_placeholders

    # 1. Name missing from doc.getGraphicObjects() is treated as deleted without calling getAnchor()
    model = MagicMock()
    model.getGraphicObjects.return_value.hasByName.return_value = False
    original = MagicMock()
    original.getAnchor.side_effect = AssertionError("getAnchor must not be called when name is missing")
    assert image_placeholders._deleted_by_the_edit(model, original, "Picture 1") is True
    original.getAnchor.assert_not_called()
    assert model.getGraphicObjects.return_value.hasByName.call_args.args == ("Picture 1",)

    # 2. Name present in doc.getGraphicObjects() proceeds to check anchor
    model = MagicMock()
    model.getGraphicObjects.return_value.hasByName.return_value = True
    model.getPropertyValue.return_value = False  # review off
    original = MagicMock()
    assert image_placeholders._deleted_by_the_edit(model, original, "Picture 1") is False
    original.getAnchor.assert_called_once()

    # 3. Non-disposal lookup failures are treated as deleted
    model = MagicMock()
    model.getGraphicObjects.side_effect = RuntimeError("collection lookup failed")
    original = MagicMock()
    original.getAnchor.side_effect = AssertionError("getAnchor must not be called on lookup failure")
    assert image_placeholders._deleted_by_the_edit(model, original, "Picture 1") is True
    original.getAnchor.assert_not_called()

    # 4. Disposal lookup failure is re-raised
    model = MagicMock()
    model.getGraphicObjects.side_effect = DocumentDisposedError("doc disposed")
    with pytest.raises(DocumentDisposedError):
        image_placeholders._deleted_by_the_edit(model, MagicMock(), "Picture 1")


def test_capture_region_images_unwraps_prefixes_and_refuses_unknown_empty():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import image_placeholders

    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda p: MagicMock(value="AT_PARAGRAPH") if p == "AnchorType" else p
    graphics = MagicMock()
    graphics.getElementNames.return_value = ("Logo",)
    graphics.hasByName.side_effect = lambda n: n == "Logo"
    graphics.getByName.return_value = obj
    model = MagicMock()
    model.getGraphicObjects.return_value = graphics
    model.getEmbeddedObjects.return_value.getElementNames.return_value = ()
    model.getEmbeddedObjects.return_value.hasByName.return_value = False
    text_obj = MagicMock()

    html = (
        "\n<!--Next 'div' is emulating the top height of a draw:frame.-->\n"
        '<div style="height:0.3cm;">&nbsp;</div>'
        "\n<!--Next 'div' is a draw:frame. -->\n"
        '<div id="Logo"><img src="" alt="L"/></div>'
        '<div style="clear:both;">\xa0</div>'
        '<img src="data:image/png;base64,AA==" alt="bare"/>'
    )
    swapped, images = image_placeholders.capture_region_images(model, text_obj, html)
    assert len(images) == 1
    assert images[0].name == "Logo"
    assert images[0].no_data is True
    assert "emulating the top height" not in swapped
    assert "clear:both" not in swapped
    assert f'<img name="{images[0].marker}" border="0"' in swapped
    assert "data:image/png;base64," in swapped
    assert '<img src="data:image/png;base64,AA==" alt="bare"/>' in swapped

    prefix_placeholder = (
        "\n<!--Next 'div' is emulating the top height of a draw:frame.-->\n"
        '<div style="height:0.3cm;">&nbsp;</div>'
        "\n<!--Next 'span' is a draw:frame. -->\n"
        '<span id="Logo"><img src="" alt="L"/></span>'
        '<div style="clear:both;">&nbsp;</div>'
    )
    assert image_placeholders._IMAGE_PLACEHOLDER_RE.sub("M", prefix_placeholder) == "M"

    with pytest.raises(ToolExecutionError, match="Missing"):
        image_placeholders.capture_region_images(model, text_obj, '<div id="Missing"><img src=""/></div>')


def test_restore_region_images_raises_on_missing_marker():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import image_placeholders

    graphics = MagicMock()
    graphics.hasByName.return_value = False
    model = MagicMock()
    model.getGraphicObjects.return_value = graphics
    item = image_placeholders._RegionImage("m1", "Logo", None, False, False)
    with pytest.raises(ToolExecutionError, match="was lost"):
        image_placeholders.restore_region_images(model, [item])


def test_capture_placeholder_images_refuses_link_inside_wrapper():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import image_placeholders

    obj = MagicMock()
    graphics = MagicMock()
    graphics.getElementNames.return_value = ("Logo",)
    graphics.hasByName.return_value = True
    graphics.getByName.return_value = obj
    model = MagicMock()
    model.getGraphicObjects.return_value = graphics
    model.getEmbeddedObjects.return_value.getElementNames.return_value = ()
    model.getEmbeddedObjects.return_value.hasByName.return_value = False

    with pytest.raises(ToolExecutionError, match="without its data"):
        image_placeholders.capture_placeholder_images(
            model, '<div id="Logo"><a href="x"><img src=""/></a></div>'
        )


def test_restore_region_images_at_page_nodata_and_in_region_dispose():
    from plugin.writer import image_placeholders

    # AT_PAGE with no_data=True restores kept.graphic before setName.
    imported_page = MagicMock()
    graphics = MagicMock()
    graphics.hasByName.return_value = True
    graphics.getByName.return_value = imported_page
    model = MagicMock()
    model.getGraphicObjects.return_value = graphics

    kept_page = image_placeholders._KeptImage(
        "m_page", "PageLogo", MagicMock(), "ORIG_GFX", MagicMock(value="AT_PAGE"), MagicMock(), {}
    )
    image_placeholders.restore_region_images(
        model, [image_placeholders._RegionImage("m_page", "PageLogo", kept_page, True, False)]
    )
    assert imported_page.Graphic == "ORIG_GFX"
    imported_page.setName.assert_called_once_with("PageLogo")

    # in_region=True when _deleted_by_the_edit is False disposes imported copy.
    imported_in = MagicMock()
    graphics.getByName.return_value = imported_in
    kept_in = image_placeholders._KeptImage(
        "m_in", "InLogo", MagicMock(), "G", MagicMock(value="AT_PARAGRAPH"), MagicMock(), {}
    )
    with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=False):
        image_placeholders.restore_region_images(
            model, [image_placeholders._RegionImage("m_in", "InLogo", kept_in, False, True)]
        )
    imported_in.dispose.assert_called_once()


def test_restore_image_placeholders_updates_hyperlink_from_marker():
    from plugin.writer import image_placeholders

    def _run(kept_image, marker_props):
        model = MagicMock()
        found = MagicMock()
        found.getPropertyValue.side_effect = lambda k: marker_props.get(k, "")
        model.findFirst.return_value = found
        with (
            patch.object(image_placeholders, "_deleted_by_the_edit", return_value=True),
            patch.object(image_placeholders, "_insert_copy") as ins,
        ):
            image_placeholders._restore_image_placeholders(model, [kept_image])
        return found, ins.call_args.kwargs["props"]

    # Originally linked and URL changed: name and target kept.
    kept_changed = image_placeholders._KeptImage(
        "m1", "Pic1", MagicMock(), "G1", MagicMock(value="AT_PARAGRAPH"), MagicMock(),
        {"HyperLinkURL": "https://old.example", "HyperLinkName": "nm", "HyperLinkTarget": "_blank"},
    )
    _, props = _run(kept_changed, {"HyperLinkURL": "https://new.example"})
    assert props["HyperLinkURL"] == "https://new.example"
    assert props["HyperLinkName"] == "nm"
    assert props["HyperLinkTarget"] == "_blank"

    # Originally linked and marker URL empty: all three cleared.
    _, props = _run(kept_changed, {"HyperLinkURL": ""})
    assert props["HyperLinkURL"] == ""
    assert props["HyperLinkName"] == ""
    assert props["HyperLinkTarget"] == ""

    # linked=True and originally unlinked: all three taken from marker, marker link cleared.
    kept_wrapped = image_placeholders._KeptImage(
        "m2", "Pic2", MagicMock(), "G2", MagicMock(value="AT_PARAGRAPH"), MagicMock(),
        {}, linked=True,
    )
    found, props = _run(
        kept_wrapped,
        {"HyperLinkURL": "https://new.example", "HyperLinkName": "n2", "HyperLinkTarget": "_blank"},
    )
    assert props["HyperLinkURL"] == "https://new.example"
    assert props["HyperLinkName"] == "n2"
    assert props["HyperLinkTarget"] == "_blank"
    found.setPropertyValue.assert_called_once_with("HyperLinkURL", "")

    # Not linked and originally unlinked: link props untouched.
    kept_unlinked = image_placeholders._KeptImage(
        "m3", "Pic3", MagicMock(), "G3", MagicMock(value="AT_PARAGRAPH"), MagicMock(),
        {},
    )
    found, props = _run(kept_unlinked, {"HyperLinkURL": "https://text.example"})
    assert "HyperLinkURL" not in props
    found.setPropertyValue.assert_not_called()


@pytest.mark.parametrize(("markup", "want_linked", "check_clean"), [
    (
        '<a href="https://a/1">\n<!--Next \'div\' is a draw:frame. -->\n'
        '<div id="Pic1"><img src=""/></div><div style="clear:both;">&nbsp;</div></a>',
        [True], False,
    ),
    (
        '\n<!--Next \'div\' is a draw:frame. -->\n<a href="https://a/2">'
        '<div id="Pic1"><img src=""/></div></a><div style="clear:both;">&nbsp;</div>',
        [True], True,
    ),
    (
        '\n<!--Next \'span\' is a draw:frame. -->\n<a href="https://a/3" target="_blank">'
        '<span id="Pic1"><img src=""/></span></a>',
        [True], True,
    ),
    ("<a href='https://a/4'><div id=\"Pic1\"><img src=\"\"/></div></a>", [True], False),
    (
        '<a href="https://outer"><a href="https://inner"><div id="Pic1"><img src=""/></div></a></a>',
        [True], False,
    ),
    (
        '<a href="https://a/5"><span id="Pic1"><img src=""/></span><span id="Pic2"><img src=""/></span></a>',
        [True, True], False,
    ),
    ('<a href="https://t/1">before <span id="Pic1"><img src=""/></span> after</a>', [False], False),
    ('<a href="https://t/2"><span id="Pic1"><img src=""/></span> after</a>', [False], False),
    ('<a name="bm"><div id="Pic1"><img src=""/></div></a>', [False], False),
    ('<a data-href="https://t/3"><div id="Pic1"><img src=""/></div></a>', [False], False),
])
def test_capture_placeholder_images_detects_picture_links(markup, want_linked, check_clean):
    from plugin.writer.image_placeholders import capture_placeholder_images

    swapped, kept = capture_placeholder_images(_graphics_doc("Pic1", "Pic2"), markup)
    assert [k.linked for k in kept] == want_linked
    if check_clean:
        assert "draw:frame" not in swapped
        assert "clear:both" not in swapped


def test_capture_placeholder_images_keeps_horizontal_space_before_closing_a():
    from plugin.writer.image_placeholders import capture_placeholder_images

    swapped_space, kept_space = capture_placeholder_images(
        _graphics_doc("Pic1"),
        '<a href="https://a/6"><span id="Pic1"><img src=""/></span> </a>caption',
    )
    assert [k.linked for k in kept_space] == [True]
    assert swapped_space.endswith("</a> caption")

    swapped_nl, kept_nl = capture_placeholder_images(
        _graphics_doc("Pic1"),
        '<a href="https://a/7"><span id="Pic1"><img src=""/></span>\n</a>caption',
    )
    assert [k.linked for k in kept_nl] == [True]
    assert swapped_nl.endswith("</a>caption")

    swapped_crlf, kept_crlf = capture_placeholder_images(
        _graphics_doc("Pic1"),
        '<a href="https://a/8"><span id="Pic1"><img src=""/></span>\r\n</a>caption',
    )
    assert [k.linked for k in kept_crlf] == [True]
    assert swapped_crlf.endswith("</a>caption")


def _prop_obj(props: dict[str, str]):
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: props.get(name, "")
    return obj


def test_capture_placeholder_images_refuses_embedded_object_with_helpful_message():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.image_placeholders import capture_placeholder_images

    model = _graphics_doc()
    model.getEmbeddedObjects.return_value.getElementNames.return_value = ("Object1", "Chart 1")
    model.getEmbeddedObjects.return_value.hasByName.side_effect = lambda name: name in ("Object1", "Chart 1")
    with pytest.raises(ToolExecutionError, match="embedded object") as exc_info:
        capture_placeholder_images(model, '<span id="Object1"><img src=""/></span>')
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "'Object1'" in str(exc_info.value)
    assert "target='search'" in str(exc_info.value)

    with pytest.raises(ToolExecutionError, match="embedded object") as spaced_exc:
        capture_placeholder_images(model, '<span id="Chart_1"><img src=""/></span>')
    assert spaced_exc.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "'Chart 1'" in str(spaced_exc.value)

    with pytest.raises(ToolExecutionError) as mixed_exc:
        capture_placeholder_images(
            model, '<span id="Object1"><img src=""/></span><span id="MissingPic"><img src=""/></span>'
        )
    assert mixed_exc.value.code == "OBJECT_IN_REPLACE_RANGE"
    msg = str(mixed_exc.value)
    assert "'Object1'" in msg and "'MissingPic'" in msg
    assert "target='search'" in msg and "include_images=true" in msg


def test_region_unlinked_picture_inside_text_link_keeps_link_untouched():
    from plugin.writer.image_placeholders import capture_region_images, restore_region_images

    orig_props = {"HyperLinkURL": "", "HyperLinkName": "", "HyperLinkTarget": ""}
    orig = _prop_obj(orig_props)
    orig.getPropertyValue.side_effect = lambda name: {
        "Graphic": MagicMock(),
        "AnchorType": MagicMock(value="AT_CHARACTER"),
        **orig_props,
    }[name]
    model = _graphics_doc("Pic1")
    graphics = model.getGraphicObjects.return_value
    graphics.getByName.return_value = orig
    text_obj = MagicMock()

    with patch("plugin.writer.image_placeholders.uno_same", return_value=True):
        swapped, images = capture_region_images(
            model, text_obj, '<p><a href="https://text/l">before <span id="Pic1"><img src=""/></span> after</a></p>'
        )
    assert images[0].linked is False

    imported = _prop_obj({"HyperLinkURL": "https://text/l", "HyperLinkName": "", "HyperLinkTarget": ""})
    graphics.hasByName.side_effect = lambda name: name == images[0].marker
    graphics.getByName.side_effect = lambda name: imported if name == images[0].marker else orig
    with patch("plugin.writer.image_placeholders._deleted_by_the_edit", return_value=False):
        restore_region_images(model, images)
    orig.setPropertyValue.assert_not_called()


def test_keep_placeholder_images_preserves_pyuno_exception_without_restoring():
    from plugin.writer.image_placeholders import keep_placeholder_images
    from tests.uno_fakes import PyUnoSimulatedException

    model = MagicMock()
    kept_sentinel = [MagicMock()]
    err = PyUnoSimulatedException("import failed")

    with patch("plugin.writer.image_placeholders._restore_image_placeholders") as restore:
        with pytest.raises(PyUnoSimulatedException) as caught:
            with keep_placeholder_images(model, "<p>x</p>", pre_swapped=("<p>swapped</p>", kept_sentinel)) as swapped:
                assert swapped == "<p>swapped</p>"
                raise err

    assert caught.value is err
    restore.assert_not_called()


def _frame_doc(frames=(), shapes=(), embedded=()):
    from types import SimpleNamespace

    model = MagicMock()
    model.getGraphicObjects.return_value.getElementNames.return_value = ()
    model.getGraphicObjects.return_value.hasByName.return_value = False
    frame_map = {}
    for spec in frames:
        name, anchor = spec[0], spec[1]
        body_text = spec[2] if len(spec) > 2 else ""
        obj = MagicMock()
        obj.getPropertyValue.side_effect = lambda p, a=anchor: SimpleNamespace(value=a) if p == "AnchorType" else None
        obj.getText.return_value.createEnumeration.return_value = None
        obj.getText.return_value.getString.return_value = body_text
        frame_map[name] = obj
    tf = model.getTextFrames.return_value
    tf.getElementNames.return_value = list(frame_map.keys())
    tf.hasByName.side_effect = lambda name: name in frame_map
    tf.getByName.side_effect = lambda name: frame_map[name]

    shape_objs = []
    for spec in shapes:
        name, shape_type, anchor = spec[0], spec[1], spec[2]
        body_text = spec[3] if len(spec) > 3 else ""
        s = MagicMock()
        s.getName.return_value = name
        s.getShapeType.return_value = shape_type
        s.getPropertyValue.side_effect = lambda p, a=anchor: (
            SimpleNamespace(value=a) if p == "AnchorType" else (False if p == "TextBox" else None)
        )
        s.getText.return_value.createEnumeration.return_value = None
        s.getText.return_value.getString.return_value = body_text
        shape_objs.append(s)
    dp = model.getDrawPage.return_value
    dp.getCount.return_value = len(shape_objs)
    dp.getByIndex.side_effect = lambda idx: shape_objs[idx]

    emb_map = {}
    for spec in embedded:
        name, anchor = spec[0], spec[1]
        formula = spec[2] if len(spec) > 2 else ""
        e = MagicMock()
        e.getPropertyValue.side_effect = lambda p, a=anchor: SimpleNamespace(value=a) if p == "AnchorType" else None
        e.getEmbeddedObject.return_value.Formula = formula
        emb_map[name] = e
    em = model.getEmbeddedObjects.return_value
    em.getElementNames.return_value = list(emb_map.keys())
    em.hasByName.side_effect = lambda name: name in emb_map
    em.getByName.side_effect = lambda name: emb_map[name]

    ctrl = model.getCurrentController.return_value
    ctrl.select.side_effect = lambda target: setattr(ctrl.getSelection, "return_value", target)
    return model


def test_markup_skeleton_detects_formatting_and_style_only_edits():
    from plugin.writer.image_placeholders import _markup_skeleton

    base = '<p class="P1" data-lo-style="Framecontents">DRAFT</p></div></div>'
    same_layout_diff_class = '<p class="P9" data-lo-style="Framecontents">DRAFT</p></div></div>'
    bolded = '<p class="P1" data-lo-style="Framecontents"><b>DRAFT</b></p></div></div>'
    stronged = '<p class="P1" data-lo-style="Framecontents"><strong>DRAFT</strong></p></div></div>'
    restyled = '<p class="P1" data-lo-style="Heading1">DRAFT</p></div></div>'
    listed = '<ul><li><p data-lo-style="Framecontents">DRAFT</p></li></ul></div></div>'
    colored = '<p data-lo-style="Framecontents"><span style="color:#ff0000">DRAFT</span></p></div></div>'

    assert _markup_skeleton(base) == _markup_skeleton(same_layout_diff_class)
    assert _markup_skeleton(bolded) == _markup_skeleton(stronged)
    assert _markup_skeleton(base) != _markup_skeleton(bolded)
    assert _markup_skeleton(base) != _markup_skeleton(restyled)
    assert _markup_skeleton(base) != _markup_skeleton(listed)
    assert _markup_skeleton(base) != _markup_skeleton(colored)
    assert _markup_skeleton("<p><b>red</b> blue</p>") != _markup_skeleton("<p>red <b>blue</b></p>")
    assert _markup_skeleton("<p><b>red</b> blue</p>") == _markup_skeleton("<p><strong>red</strong>  blue</p>")
    assert _markup_skeleton("\n<p>DRAFT</p>\n") == _markup_skeleton("<p>DRAFT</p>")
    assert _markup_skeleton("<p>a&nbsp;b</p>") == _markup_skeleton("<p>a b</p>")
    assert _markup_skeleton('<p>Cap <img src=""/></p>') != _markup_skeleton(
        '<p>Cap <img src="data:image/png;base64,AAAA"/></p>'
    )
    assert _markup_skeleton('<p>Cap <img src=""/></p>') == _markup_skeleton("<p>Cap <img src=''/></p>")
    headed = '<h1><a id="a__Plain_Heading"><span/></a>Plain Heading</h1>'
    assert _markup_skeleton(headed) == _markup_skeleton("<h1>Plain Heading</h1>")


def test_capture_stores_none_transferable_when_select_does_not_reach_target():
    from plugin.writer.image_placeholders import _KeptFrame, capture_placeholder_images

    model = _frame_doc(frames=[("HiddenBox", "AT_PARAGRAPH", "Secret")])
    ctrl = model.getCurrentController.return_value
    # Simulate GotoFly failing: select() succeeds silently while getSelection() stays on another object.
    ctrl.select.side_effect = None
    ctrl.getSelection.return_value = MagicMock()

    html = '<div id="HiddenBox"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>Secret</p></div></div>'
    _swapped, kept = capture_placeholder_images(model, html)
    assert len(kept) == 1 and isinstance(kept[0], _KeptFrame)
    assert kept[0].transferable is None
    ctrl.getTransferable.assert_not_called()


@pytest.mark.parametrize(("real_name", "exported_id"), [
    ("Picture 1", "Picture_1"),
    ("1.Logo (a)", "a_1_Logo__a_"),
    ("Ünïcode 图", "_n_code__"),
    ('Logo & "Co" <1>', "Logo____Co___1_"),
    ("Pic.1,2;3:4", "Pic_1_2_3_4"),
    ("it's", "it_s"),
])
def test_capture_placeholder_images_resolves_translated_picture_names(real_name, exported_id):
    """FRAMES-03: Word names pictures 'Picture 1'; exported ids resolve via the filter name map."""
    from plugin.writer.image_placeholders import capture_placeholder_images, capture_region_images

    model = _graphics_doc(real_name)
    html = f'<p>Text <span class="graphic-fr1" id="{exported_id}"><img src=""/></span> end.</p>'
    swapped, kept = capture_placeholder_images(model, html)
    assert [k.name for k in kept] == [real_name]
    assert "<img" not in swapped
    assert kept[0].marker in swapped

    obj = model.getGraphicObjects.return_value.getByName.return_value
    obj.getPropertyValue.side_effect = lambda p: MagicMock(value="AT_PARAGRAPH") if p == "AnchorType" else ""
    r_swapped, r_images = capture_region_images(model, MagicMock(), html)
    assert [img.name for img in r_images] == [real_name]
    assert f'name="{r_images[0].marker}"' in r_swapped


@pytest.mark.parametrize(("names", "exported_id"), [
    (("Pic 1", "Pic_1"), "Pic_1"),
    (("Fig 1", "Fig.1"), "Fig_1"),
])
def test_capture_placeholder_images_refuses_colliding_picture_ids(names, exported_id):
    """FRAMES-04: two pictures mapping to the same exported id must be refused, naming both."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.image_placeholders import capture_placeholder_images, capture_region_images

    model = _graphics_doc(*names)
    html = (
        f'<div id="{exported_id}"><img src=""/></div>'
        f'<div id="{exported_id}"><img src=""/></div>'
    )
    with pytest.raises(ToolExecutionError) as exc_info:
        capture_placeholder_images(model, html)
    msg = str(exc_info.value)
    assert all(repr(n) in msg for n in names), msg
    assert repr(exported_id) in msg

    with pytest.raises(ToolExecutionError) as reg_exc:
        capture_region_images(model, MagicMock(), html)
    reg_msg = str(reg_exc.value)
    assert all(repr(n) in reg_msg for n in names), reg_msg

    # When the <img> already carries inline data (include_images=True), colliding ids do not
    # lose image data: skip layout lookup and keep the image with its inline payload.
    with_data = f'<div id="{exported_id}"><img src="data:image/png;base64,AA=="/></div>'
    swapped, images = capture_region_images(model, MagicMock(), with_data)
    assert len(images) == 1
    assert images[0].name == exported_id
    assert images[0].kept is None
    assert images[0].no_data is False
    assert images[0].in_region is False
    assert 'src="data:image/png;base64,AA=="' in swapped


def test_capture_moves_at_paragraph_frame_marker_to_block_end():
    """AT_PARAGRAPH frame markers move to the end of their host paragraph (before odfLiEnd/block tags
    such as <hr>); AT_CHARACTER frame markers remain at their inline character position."""
    from plugin.writer.image_placeholders import capture_placeholder_images

    model = _frame_doc(
        frames=[
            ("Box1", "AT_PARAGRAPH", "Frame body"),
            ("HrBox", "AT_PARAGRAPH", "Before rule"),
            ("CharBox", "AT_CHARACTER", "Char body"),
        ]
    )
    html = (
        '<ol><li><div data-lo-style="Standard">'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="Box1">'
        '<!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div><p>Frame body</p></div></div><div style="clear:both;">&nbsp;</div>'
        'Two with frame<span class="odfLiEnd"/>\xa0</div></li></ol>'
        '<div data-lo-style="Standard">'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="HrBox">'
        '<!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div><p>Before rule</p></div></div><div style="clear:both;">&nbsp;</div>'
        'Above<hr/>Below</div>'
        '<p>Lead '
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="CharBox">'
        '<!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div><p>Char body</p></div></div><div style="clear:both;">&nbsp;</div>'
        'tail</p>'
    )
    swapped, kept = capture_placeholder_images(model, html)
    by_name = {k.name: k.marker for k in kept}
    assert f'Two with frame{by_name["Box1"]}<span class="odfLiEnd"/>' in swapped, swapped
    assert f'Above{by_name["HrBox"]}<hr/>Below' in swapped, swapped
    assert f'Lead {by_name["CharBox"]}tail</p>' in swapped, swapped


def test_strip_text_box_frames_drops_frame_text_keeps_pictures():
    from plugin.writer.image_placeholders import strip_text_box_frames

    with_frame = (
        "<p>Before "
        "<!--Next 'div' is a draw:frame. -->\n"
        '<div style="width:1in; float:left" id="Box1">'
        "<!--Next 'div' was a 'draw:text-box'.-->"
        '<div><p>Frame body</p></div></div><div style="clear:both;">&nbsp;</div>'
        "after</p>"
    )
    assert strip_text_box_frames(with_frame) == "<p>Before after</p>"

    assert strip_text_box_frames(_FRAME) == _FRAME

    unclosed = (
        "<p>Lead "
        "<!--Next 'div' is a draw:frame. -->\n"
        '<div id="Broken"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>Inside</p>'
    )
    assert strip_text_box_frames(unclosed) == unclosed


def test_capture_frame_wrappers_compares_pictures_by_wrapper_id_and_blank_src():
    from plugin.writer.image_placeholders import _capture_frame_wrappers

    def _box(pic_a_src: str, pic_b_src: str, *, swap: bool = False) -> str:
        first = f'<span id="A"><img src="{pic_a_src}"/></span>'
        second = f'<span id="B"><img src="{pic_b_src}"/></span>'
        pics = f"{second}{first}" if swap else f"{first}{second}"
        return (
            "<!--Next 'div' is a draw:frame. -->\n"
            '<div id="Box"><!--Next \'div\' was a \'draw:text-box\'.-->'
            f"<div><p>{pics}Cap</p></div></div>"
        )

    live_a = "data:image/png;base64,AAAA"
    live_b = "file:///two.png"
    live_html = _box(live_a, live_b)
    blank_html = _box("", "")

    def _fake_export(_model, _ctx, *, scope="full", include_images=False):
        assert scope == "full"
        return live_html if include_images else blank_html

    model = _frame_doc(frames=[("Box", "AT_PARAGRAPH", "Cap")])

    with patch("plugin.writer.html_export.document_to_content", side_effect=_fake_export):
        # All blank, all filled, and mixed blank/filled all keep the unchanged box.
        for written in (blank_html, live_html, _box("", live_b)):
            swapped, kept = _capture_frame_wrappers(model, written, "nonce1", ctx=object())
            assert len(kept) == 1 and kept[0].name == "Box"
            assert kept[0].marker in swapped

        # Swapped blank pictures and changed URL do not keep the box.
        for edited in (_box("", "", swap=True), _box("", "file:///other.png")):
            swapped, kept = _capture_frame_wrappers(model, edited, "nonce1", ctx=object())
            assert kept == []
            assert swapped == edited


def test_capture_frame_wrappers_refuses_edited_custom_shape():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.image_placeholders import _capture_frame_wrappers

    model = _frame_doc(shapes=[("MyBox", "com.sun.star.drawing.CustomShape", "AT_PARAGRAPH", "Inside box")])
    edited = (
        "<!--Next 'div' is a draw:frame. -->\n"
        '<div id="MyBox"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>Edited box</p></div></div>'
    )
    with pytest.raises(ToolExecutionError) as refused:
        _capture_frame_wrappers(model, edited, "nonce3", full_document=True)
    assert refused.value.code == "OBJECT_IN_REPLACE_RANGE"

    swapped, kept = _capture_frame_wrappers(model, edited, "nonce3")
    assert kept == []
    assert "Edited box" in swapped

    unchanged = (
        "<!--Next 'div' is a draw:frame. -->\n"
        '<div id="MyBox"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>Inside box</p></div></div>'
    )
    swapped, kept = _capture_frame_wrappers(model, unchanged, "nonce3", full_document=True)
    assert len(kept) == 1 and kept[0].name == "MyBox"
    assert kept[0].marker in swapped


def test_capture_frame_wrappers_exports_once_and_keeps_formatting_edit():
    from plugin.writer.image_placeholders import _capture_frame_wrappers

    live_html = (
        "<!--Next 'div' is a draw:frame. -->\n"
        '<div id="Box"><!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div><p><span id="A"><img src="data:image/png;base64,AAAA"/></span>Cap</p></div></div>'
    )
    edited_html = (
        "<!--Next 'div' is a draw:frame. -->\n"
        '<div id="Box"><!--Next \'div\' was a \'draw:text-box\'.-->'
        '<div><p><span id="A"><img src=""/></span><b>Cap</b></p></div></div>'
    )
    model = _frame_doc(frames=[("Box", "AT_PARAGRAPH", "Cap")])

    with patch(
        "plugin.writer.html_export.document_to_content",
        side_effect=[live_html, RuntimeError("export failed")],
    ) as fake_export:
        swapped, kept = _capture_frame_wrappers(model, edited_html, "nonce2", ctx=object())

    assert kept == []
    assert "<b>Cap</b>" in swapped
    assert fake_export.call_count == 1


def test_deleted_by_the_edit_walks_enclosing_text_frames():
    from plugin.writer import image_placeholders

    def _model_recording():
        model = MagicMock()
        model.getGraphicObjects.return_value.hasByName.return_value = True
        model.getPropertyValue.return_value = True
        return model

    # Picture inside a paragraph-anchored text box struck by a pending deletion counts as deleted.
    box = MagicMock()
    box.getImplementationName.return_value = "SwXTextFrame"
    box_anchor = MagicMock()
    box_anchor.getText.return_value.getImplementationName.return_value = "SwXBodyText"
    box.getAnchor.return_value = box_anchor

    pic = MagicMock()
    pic_anchor = MagicMock()
    pic_anchor.getText.return_value = box
    pic.getAnchor.return_value = pic_anchor

    with patch.object(image_placeholders, "TrackedDeletions") as td_cls:
        td_cls.return_value.removes_anchored.side_effect = lambda obj: obj is box
        assert image_placeholders._deleted_by_the_edit(_model_recording(), pic, "Logo") is True

    # Picture inside a table cell inside a struck text box also counts as deleted.
    cell = MagicMock()
    cell.getImplementationName.return_value = "SwXCell"
    cell.getPropertyValue.side_effect = lambda prop: box if prop == "ParentText" else None
    pic_in_cell = MagicMock()
    pic_in_cell.getAnchor.return_value.getText.return_value = cell

    with patch.object(image_placeholders, "TrackedDeletions") as td_cls:
        td_cls.return_value.removes_anchored.side_effect = lambda obj: obj is box
        assert image_placeholders._deleted_by_the_edit(_model_recording(), pic_in_cell, "Logo") is True

    # Picture inside a page-anchored text box (anchor is None) exits before AnchorType / table checks.
    page_box = MagicMock()
    page_box.getImplementationName.return_value = "SwXTextFrame"
    page_box.getAnchor.return_value = None
    page_box.getPropertyValue.side_effect = AssertionError("AnchorType must not be read when anchor is None")
    pic_in_page_box = MagicMock()
    pic_in_page_box.getAnchor.return_value.getText.return_value = page_box

    with (
        patch.object(image_placeholders, "TrackedDeletions") as td_cls,
        patch.object(image_placeholders, "table_is_all_deleted") as table_deleted,
    ):
        td_cls.return_value.removes_anchored.return_value = False
        assert image_placeholders._deleted_by_the_edit(_model_recording(), pic_in_page_box, "Logo") is False
        table_deleted.assert_not_called()


def test_draw_shapes_by_id_skips_writer_layout_copies():
    from plugin.doc import text_helpers
    from plugin.writer import image_placeholders

    header = MagicMock()
    header.getImplementationName.return_value = "SwXHeadFootText"

    def _shape(name, shape_type="com.sun.star.drawing.RectangleShape", anchor_type="AT_PARAGRAPH"):
        s = MagicMock()
        s.getName.return_value = name
        s.getShapeType.return_value = shape_type
        s.getPropertyValue.side_effect = lambda prop: SimpleNamespace(value=anchor_type) if prop == "AnchorType" else None
        s.getAnchor.return_value.getText.return_value = header
        return s

    copy_1, copy_2, master = _shape("Logo"), _shape("Logo"), _shape("Logo")
    twin_a_copy, twin_a, twin_b_copy, twin_b = _shape("Twin"), _shape("Twin"), _shape("Twin"), _shape("Twin")
    frame_obj = _shape("HFrame", shape_type="FrameShape")
    raw = [copy_1, copy_2, master, twin_a_copy, twin_a, twin_b_copy, twin_b, frame_obj, frame_obj]

    model = MagicMock()
    page = model.getDrawPage.return_value
    page.getCount.return_value = len(raw)
    page.getByIndex.side_effect = lambda idx: raw[idx]

    with (
        patch.object(text_helpers, "uno_same", side_effect=lambda a, b: a is b),
        patch.object(text_helpers, "anchored_shapes", return_value=[master, twin_a, twin_b, frame_obj]) as anchored,
    ):
        found = image_placeholders._draw_shapes_by_id(model)
        assert found["Logo"] == [("Logo", master)]
        assert found["Twin"] == [("Twin", twin_a), ("Twin", twin_b)]
        assert "HFrame" not in found
        assert anchored.call_count == 1

    # A failed anchor walk fails open and keeps the shapes.
    with (
        patch.object(text_helpers, "uno_same", side_effect=lambda a, b: a is b),
        patch.object(text_helpers, "anchored_shapes", side_effect=RuntimeError("boom")),
    ):
        kept = image_placeholders._draw_shapes_by_id(model)
        assert kept["Logo"] == [("Logo", copy_1), ("Logo", copy_2), ("Logo", master)]


def test_deleted_by_the_edit_matches_shapes_by_identity():
    from plugin.writer import image_placeholders

    def _shape(name: str) -> MagicMock:
        s = MagicMock()
        s.getName.return_value = name
        s.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
        return s

    unnamed = _shape("")
    deleted_dup = _shape("Text Box 1")
    surviving_dup = _shape("Text Box 1")

    model = MagicMock()
    model.getPropertyValue.return_value = False
    page = model.getDrawPage.return_value
    live = [unnamed, surviving_dup]
    page.getCount.side_effect = lambda: len(live)
    page.getByIndex.side_effect = lambda idx: live[idx]

    with patch.object(image_placeholders, "uno_same", side_effect=lambda a, b: a is b):
        # Unnamed surviving shape is still live; deleted duplicate-named shape counts as deleted
        # even while another shape with the same name remains on the draw page.
        assert image_placeholders._deleted_by_the_edit(model, unnamed, "", kind="shape") is False
        assert image_placeholders._deleted_by_the_edit(model, deleted_dup, "Text Box 1", kind="shape") is True
        live.remove(unnamed)
        assert image_placeholders._deleted_by_the_edit(model, unnamed, "", kind="shape") is True


def test_restore_moves_drifted_at_paragraph_shape_via_text_range():
    from plugin.writer import image_placeholders

    orig = MagicMock()
    orig.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    pos = {"HoriOrientPosition": 1305, "VertOrientPosition": 499}
    xfer = MagicMock()

    model = MagicMock()
    model.getPropertyValue.return_value = False
    um = model.getUndoManager.return_value
    um.isLocked.return_value = False
    um.getParent.return_value = None
    live = [orig]
    page = model.getDrawPage.return_value
    page.getCount.side_effect = lambda: len(live)
    page.getByIndex.side_effect = lambda idx: live[idx]

    found = MagicMock()
    found.getString.return_value = "wa12345678frm0"
    marker_cursor = found.getText.return_value.createTextCursorByRange.return_value
    model.findFirst.return_value = found

    ctrl = model.getCurrentController.return_value

    item = image_placeholders._KeptFrame(
        "wa12345678frm0",
        "Callout1",
        "shape",
        orig,
        SimpleNamespace(value="AT_PARAGRAPH"),
        xfer,
        in_replaced_range=True,
        position=pos,
    )

    with (
        patch.object(image_placeholders, "uno_same", side_effect=lambda a, b: a is b),
        patch.object(image_placeholders, "_same_paragraph", return_value=False),
    ):
        image_placeholders._restore_image_placeholders(model, [item])

    orig.setPropertyValue.assert_called_once_with("TextRange", marker_cursor.getStart.return_value)
    orig.dispose.assert_not_called()
    ctrl.insertTransferable.assert_not_called()
    found.setString.assert_called_once_with("")
    um.addUndoAction.assert_called_once()
    action = um.addUndoAction.call_args.args[0]
    action.redo()
    assert orig.setPropertyValue.call_count == 2
    assert orig.setPropertyValue.call_args.args == ("TextRange", marker_cursor.getStart.return_value)

    # A failed shape move propagates so callers roll back the write.
    orig_fail = MagicMock()
    orig_fail.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    orig_fail.setPropertyValue.side_effect = RuntimeError("move failed")
    live[:] = [orig_fail]
    with (
        patch.object(image_placeholders, "uno_same", side_effect=lambda a, b: a is b),
        patch.object(image_placeholders, "_same_paragraph", return_value=False),
        pytest.raises(RuntimeError, match="move failed"),
    ):
        image_placeholders._restore_image_placeholders(model, [item._replace(original=orig_fail)])

    # Recording mode leaves a surviving drifted shape untouched (does not move or dispose it).
    orig_rec = MagicMock()
    orig_rec.getShapeType.return_value = "com.sun.star.drawing.CustomShape"
    live[:] = [orig_rec]
    model.getPropertyValue.return_value = True
    ctrl.insertTransferable.reset_mock()
    item_rec = item._replace(original=orig_rec)
    with (
        patch.object(image_placeholders, "uno_same", side_effect=lambda a, b: a is b),
        patch.object(image_placeholders, "_same_paragraph", return_value=False),
        patch.object(image_placeholders, "_deleted_by_the_edit", return_value=False),
    ):
        image_placeholders._restore_image_placeholders(model, [item_rec])

    orig_rec.setPropertyValue.assert_not_called()
    orig_rec.dispose.assert_not_called()
    ctrl.insertTransferable.assert_not_called()


def test_dispose_rebuilt_frames_disposes_matching_and_keeps_others() -> None:
    """Rebuilt frame wrappers dispose matching AT_PARAGRAPH and AT_CHARACTER frames and keep others."""
    from plugin.tests.testing_utils import FakeUnoEnum
    from plugin.writer import image_placeholders

    def _named_obj(name: str) -> MagicMock:
        obj = MagicMock()
        obj.getName.return_value = name
        return obj

    at_para_match = _named_obj("Keep Box")
    at_para_kept = _named_obj("Keep Box")
    at_para_other = _named_obj("OtherBox")
    unnamed = _named_obj("")
    at_char_match = _named_obj("CharBox")

    frame_portion = MagicMock()
    frame_portion.getPropertyValue.side_effect = lambda p: "Frame" if p == "TextPortionType" else ""
    frame_portion.createContentEnumeration.return_value = FakeUnoEnum([at_char_match])

    para = MagicMock()
    para.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.Paragraph"
    para.createContentEnumeration.return_value = FakeUnoEnum([at_para_match, at_para_kept, at_para_other, unnamed])
    para.createEnumeration.return_value = FakeUnoEnum([frame_portion])

    rng = MagicMock()
    rng.getText.return_value.createTextCursorByRange.return_value = rng
    rng.createEnumeration.return_value = FakeUnoEnum([para])

    # Plain HTML with no rebuilt wrapper is a no-op and does not enumerate the range.
    image_placeholders.dispose_rebuilt_frames(rng, "<p>Plain text</p>")
    rng.getText.assert_not_called()
    rng.createEnumeration.assert_not_called()

    prepared = (
        '<div id="Keep_Box"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>Edited</p></div></div>'
        '<div id="CharBox"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>Edited 2</p></div></div>'
        '<div id="unnamed"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>No match</p></div></div>'
    )
    with patch.object(image_placeholders, "uno_same", side_effect=lambda a, b: a is b):
        image_placeholders.dispose_rebuilt_frames(rng, prepared, keep=(at_para_kept,))

    at_para_match.dispose.assert_called_once_with()
    at_char_match.dispose.assert_called_once_with()
    at_para_kept.dispose.assert_not_called()
    at_para_other.dispose.assert_not_called()
    unnamed.dispose.assert_not_called()
