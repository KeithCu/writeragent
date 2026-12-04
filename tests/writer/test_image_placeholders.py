# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for plugin.writer.image_placeholders."""

from __future__ import annotations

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


def test_swap_image_placeholders_turns_each_named_frame_into_a_marker():
    from plugin.writer.image_placeholders import capture_placeholder_images

    model = _graphics_doc("Assinatura", "Selo")
    content = _FRAME + '<p>Texto <span class="graphic-fr2" id="Selo"><img src=""/></span> depois.</p>'
    swapped, kept = capture_placeholder_images(model, content)
    assert [k.name for k in kept] == ["Assinatura", "Selo"]
    assert "<img" not in swapped and "clear:both" not in swapped  # no stray empty paragraph either
    assert swapped.count(kept[0].marker) == 1 and "Pelotas." in swapped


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

    with pytest.raises(ToolExecutionError, match="'Assinatura'"):
        capture_placeholder_images(_graphics_doc(), _FRAME)
    with pytest.raises(ToolExecutionError, match="without its data"):
        capture_placeholder_images(_graphics_doc(), '<p>Novo <img src=""/> texto</p>')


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


def test_restore_only_drops_the_marker_when_the_original_stayed():
    """A search replace of a paragraph's text keeps the paragraph and its picture: no duplicate."""

    from plugin.writer import image_placeholders

    for anchor, deleted in (("AT_PARAGRAPH", False), ("AT_PAGE", True)):
        model = MagicMock()
        found = model.findFirst.return_value
        with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=deleted):
            image_placeholders._restore_image_placeholders(model, [_kept(anchor)])
        found.setString.assert_called_once_with("")
        found.getText.return_value.insertTextContent.assert_not_called()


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


def test_restore_image_placeholders_passes_name():
    from plugin.writer import image_placeholders

    model = MagicMock()
    kept = [_kept()]
    with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=True) as mock_deleted:
        image_placeholders._restore_image_placeholders(model, kept)
    mock_deleted.assert_called_once_with(model, kept[0].original, kept[0].name, kind="image")

    # Missing marker case:
    model = MagicMock()
    model.findFirst.return_value = None
    with patch.object(image_placeholders, "_deleted_by_the_edit", return_value=False) as mock_deleted:
        image_placeholders._restore_image_placeholders(model, kept)
    mock_deleted.assert_called_once_with(model, kept[0].original, kept[0].name, kind="image")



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


def test_restore_image_placeholders_updates_surviving_picture_links():
    from plugin.writer.image_placeholders import _KeptImage, _restore_image_placeholders

    def _run(orig_props: dict[str, str], found_props: dict[str, str], *, linked: bool):
        orig = _prop_obj(orig_props)
        found = _prop_obj(found_props)
        model = MagicMock()
        model.findFirst.return_value = found
        kept = _KeptImage("wa1img0", "Pic1", orig, MagicMock(), MagicMock(), MagicMock(), dict(orig_props), linked=linked)
        with patch("plugin.writer.image_placeholders._deleted_by_the_edit", return_value=False):
            _restore_image_placeholders(model, [kept])
        return dict(c.args for c in orig.setPropertyValue.call_args_list)

    # Linked survivor: updates URL and keeps target.
    assert _run(
        {"HyperLinkURL": "https://old", "HyperLinkName": "", "HyperLinkTarget": "_blank"},
        {"HyperLinkURL": "https://new", "HyperLinkName": "", "HyperLinkTarget": ""},
        linked=True,
    ) == {"HyperLinkURL": "https://new"}

    # Removed <a>: clears URL, name, and target.
    assert _run(
        {"HyperLinkURL": "https://old", "HyperLinkName": "nm", "HyperLinkTarget": "_blank"},
        {"HyperLinkURL": "", "HyperLinkName": "", "HyperLinkTarget": ""},
        linked=False,
    ) == {"HyperLinkURL": "", "HyperLinkName": "", "HyperLinkTarget": ""}

    # Unlinked picture inside a text link: untouched.
    assert _run(
        {"HyperLinkURL": "", "HyperLinkName": "", "HyperLinkTarget": ""},
        {"HyperLinkURL": "https://text", "HyperLinkName": "", "HyperLinkTarget": ""},
        linked=False,
    ) == {}


def test_restore_region_images_keeps_target_on_survivor_and_reinsert():
    from plugin.writer.image_placeholders import _KeptImage, _RegionImage, restore_region_images

    orig_props = {"HyperLinkURL": "https://old", "HyperLinkName": "", "HyperLinkTarget": "_blank"}
    orig = _prop_obj(orig_props)
    imported = _prop_obj({"HyperLinkURL": "https://new", "HyperLinkName": "", "HyperLinkTarget": "", "Title": "T"})
    model = MagicMock()
    graphics = model.getGraphicObjects.return_value
    graphics.hasByName.return_value = True
    graphics.getByName.return_value = imported

    kept = _KeptImage("wa1img0", "Pic1", orig, MagicMock(), MagicMock(), MagicMock(), dict(orig_props))
    region_img = _RegionImage("wa1img0", "Pic1", kept, True, True)

    with patch("plugin.writer.image_placeholders._deleted_by_the_edit", return_value=False):
        restore_region_images(model, [region_img])
    assert dict(c.args for c in orig.setPropertyValue.call_args_list) == {"HyperLinkURL": "https://new"}

    with patch("plugin.writer.image_placeholders._deleted_by_the_edit", return_value=True), \
         patch("plugin.writer.image_placeholders._insert_copy") as ins:
        restore_region_images(model, [region_img])
    assert ins.call_args.kwargs["props"]["HyperLinkURL"] == "https://new"
    assert ins.call_args.kwargs["props"]["HyperLinkTarget"] == "_blank"


def test_capture_placeholder_images_refuses_embedded_object_with_helpful_message():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.image_placeholders import capture_placeholder_images

    model = _graphics_doc()
    model.getEmbeddedObjects.return_value.getElementNames.return_value = ("Object1", "Chart 1")
    model.getEmbeddedObjects.return_value.hasByName.side_effect = lambda name: name in ("Object1", "Chart 1")
    with pytest.raises(ToolExecutionError, match="embedded object") as exc_info:
        capture_placeholder_images(model, '<span id="Object1"><img src=""/></span>')
    assert "'Object1'" in str(exc_info.value)
    assert "target='search'" in str(exc_info.value)

    with pytest.raises(ToolExecutionError, match="embedded object") as spaced_exc:
        capture_placeholder_images(model, '<span id="Chart_1"><img src=""/></span>')
    assert "'Chart 1'" in str(spaced_exc.value)

    with pytest.raises(ToolExecutionError) as mixed_exc:
        capture_placeholder_images(
            model, '<span id="Object1"><img src=""/></span><span id="MissingPic"><img src=""/></span>'
        )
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


def test_keep_placeholder_images_restores_on_clean_exit():
    from plugin.writer.image_placeholders import keep_placeholder_images

    model = MagicMock()
    kept_sentinel = [MagicMock()]

    with patch("plugin.writer.image_placeholders._restore_image_placeholders") as restore:
        with keep_placeholder_images(model, "<p>x</p>", pre_swapped=("<p>swapped</p>", kept_sentinel)) as swapped:
            assert swapped == "<p>swapped</p>"

    restore.assert_called_once_with(model, kept_sentinel)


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


def test_capture_swaps_existing_text_frame_wrapper_and_drops_at_page():
    from plugin.writer.image_placeholders import _KeptFrame, capture_placeholder_images

    model = _frame_doc(frames=[("Box1", "AT_PARAGRAPH", "Figure 1"), ("PageBox", "AT_PAGE", "Page text")])
    html = (
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="PageBox">\n'
        '<!--Next \'div\' was a \'draw:text-box\'.-->\n'
        '<div><p>Page text</p></div></div><div style="clear:both;">&nbsp;</div>\n'
        '<div data-lo-style="Standard">\n'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="Box1">\n'
        '<!--Next \'div\' was a \'draw:text-box\'.-->\n'
        '<div><div data-lo-style="Illustration"><span id="CapPic"><img src=""/></span>Figure 1</div></div></div>'
        '<div style="clear:both;">&nbsp;</div>Host text.</div>'
        '<div style="width:1in; float:left" id="BrandNew">\n'
        '<!--Next \'div\' was a \'draw:text-box\'.-->\n'
        '<div><p>New frame</p></div></div>'
    )
    swapped, kept = capture_placeholder_images(model, html)
    assert len(kept) == 1
    assert isinstance(kept[0], _KeptFrame)
    assert kept[0].name == "Box1" and kept[0].kind == "frame"
    assert "PageBox" not in swapped and "Page text" not in swapped
    assert "CapPic" not in swapped and "<img" not in swapped
    assert kept[0].marker in swapped and "Host text." in swapped
    assert 'id="BrandNew"' in swapped and "New frame" in swapped


def test_capture_prefers_draw_shape_over_hidden_textbox_frame_and_handles_floating_math():
    from plugin.writer.image_placeholders import _KeptFrame, capture_placeholder_images

    model = _frame_doc(
        frames=[("Shape1", "AT_PARAGRAPH", "Box")],
        shapes=[("Shape1", "com.sun.star.drawing.RectangleShape", "AT_PARAGRAPH", "Box")],
        embedded=[("Object1", "AT_PARAGRAPH", "x = 1")],
    )
    html = (
        '<div data-lo-style="Standard">\n'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="Shape1">\n'
        '<!--Next \'div\' was a \'draw:text-box\'.-->\n'
        '<div><p>Box</p></div></div><div style="clear:both;">&nbsp;</div>\n'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div id="Object1">$x = 1$ </div><div style="clear:both;">&nbsp;</div>Host.</div>'
    )
    swapped, kept = capture_placeholder_images(model, html)
    assert [(k.name, k.kind) for k in kept if isinstance(k, _KeptFrame)] == [
        ("Shape1", "shape"),
        ("Object1", "embedded"),
    ]
    assert "$x = 1$" not in swapped and "Box" not in swapped and "Host." in swapped


def test_capture_leaves_edited_frame_or_floating_math_unswapped():
    from plugin.writer.image_placeholders import capture_placeholder_images

    model = _frame_doc(
        frames=[("Box1", "AT_PARAGRAPH", "DRAFT")],
        embedded=[("Object1", "AT_PARAGRAPH", "x = 1")],
    )
    html = (
        '<div data-lo-style="Standard">\n'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div style="width:1in; float:left" id="Box1">\n'
        '<!--Next \'div\' was a \'draw:text-box\'.-->\n'
        '<div><p>FINAL</p></div></div><div style="clear:both;">&nbsp;</div>\n'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div id="Object1">$x = 2$ </div><div style="clear:both;">&nbsp;</div>Host.</div>'
    )
    swapped, kept = capture_placeholder_images(model, html)
    assert kept == []
    assert "FINAL" in swapped and "$x = 2$" in swapped


def test_capture_resolves_translated_ids_and_leaves_ambiguous_names_unswapped():
    from plugin.writer.image_placeholders import _KeptFrame, capture_placeholder_images

    model = _frame_doc(
        frames=[("Text Box 1", "AT_PARAGRAPH", "Inside")],
        embedded=[("1st Formula", "AT_PARAGRAPH", "y = 3")],
    )
    html = (
        '<div data-lo-style="Standard">\n'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div id="Text_Box_1"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>Inside</p></div></div>'
        '<!--Next \'div\' is a draw:frame. -->\n'
        '<div id="a_1st_Formula">$y = 3$ </div>Host.</div>'
    )
    swapped, kept = capture_placeholder_images(model, html)
    assert [(k.name, k.kind) for k in kept if isinstance(k, _KeptFrame)] == [
        ("Text Box 1", "frame"),
        ("1st Formula", "embedded"),
    ]
    assert "Inside" not in swapped and "$y = 3$" not in swapped

    # Duplicate draw-shape names without a disambiguating target_range are left unswapped, never refused.
    dup_model = _frame_doc(
        shapes=[
            ("Text Box 2", "com.sun.star.drawing.RectangleShape", "AT_PARAGRAPH", "A"),
            ("Text Box 2", "com.sun.star.drawing.RectangleShape", "AT_PARAGRAPH", "B"),
        ],
    )
    dup_html = '<div id="Text_Box_2"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>A</p></div></div>'
    dup_swapped, dup_kept = capture_placeholder_images(dup_model, dup_html)
    assert dup_kept == []
    assert dup_swapped == dup_html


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


def test_refuse_lost_images_names_draw_layer_picture_and_notes_floating_delete():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.image_placeholders import capture_placeholder_images

    draw_model = _frame_doc(shapes=[("Picture 1", "com.sun.star.drawing.GraphicObjectShape", "AT_PARAGRAPH")])
    with pytest.raises(ToolExecutionError, match=r"drawing-layer picture.*target='search'"):
        capture_placeholder_images(draw_model, '<div id="Picture_1"><img src=""/></div>')

    with pytest.raises(ToolExecutionError, match="image_delete"):
        capture_placeholder_images(_graphics_doc(), _FRAME)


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
