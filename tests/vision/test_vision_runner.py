# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for host-side vision runner (graphic export + trusted RPC)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.doc.visual_helpers import AmbiguousGraphicNameError
from plugin.framework.errors import CalcError, DocumentDisposedError, ToolExecutionError
from plugin.vision.vision_runner import (
    _resolve_locale_candidates,
    resolve_vision_image,
    run_and_insert_vision_for_selection,
    run_trusted_vision,
)
from plugin.tests.testing_utils import DisposedException


def test_resolve_vision_image_selection_returns_raw_bytes():
    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    raw = b"fake-png-bytes"
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=graphic), patch(
        "plugin.vision.vision_runner.export_graphic_object_to_bytes", return_value=raw
    ):
        assert resolve_vision_image(ctx, doc, "") == (graphic, raw)


def test_resolve_vision_image_stamps_export_at_72_dpi():
    from plugin.tests.testing_utils import png_bytes
    from plugin.vision.vision_common import neutral_ocr_image_bytes

    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    raw = png_bytes(8, 4)
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=graphic), patch(
        "plugin.vision.vision_runner.export_graphic_object_to_bytes", return_value=raw
    ):
        _obj, data = resolve_vision_image(ctx, doc, "")
    assert data == neutral_ocr_image_bytes(raw)
    assert data != raw


def test_resolve_vision_image_selection_raises_when_no_selection():
    ctx = MagicMock()
    doc = MagicMock()
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=None):
        with pytest.raises(ToolExecutionError) as exc:
            resolve_vision_image(ctx, doc, "")
    assert exc.value.code == "NO_IMAGE_SELECTED"


def test_resolve_vision_image_selection_raises_when_export_fails():
    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=graphic), patch(
        "plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=RuntimeError("export failed")
    ):
        with pytest.raises(ToolExecutionError) as exc:
            resolve_vision_image(ctx, doc, "")
    assert exc.value.code == "IMAGE_EXPORT_FAILED"
    assert "Could not export the selected image" in str(exc.value)


def test_resolve_vision_image_selection_raises_when_export_returns_none():
    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    with patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=graphic), patch(
        "plugin.vision.vision_runner.export_graphic_object_to_bytes", return_value=None
    ):
        with pytest.raises(ToolExecutionError) as exc:
            resolve_vision_image(ctx, doc, "")
    assert exc.value.code == "NO_IMAGE_SELECTED"


@pytest.mark.parametrize("image_name", ["", "Img1"])
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: DisposedException("disposed"),
        lambda: DocumentDisposedError("closed"),
    ],
)
def test_image_export_reraises_disposed_document(image_name, exc_factory):
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=MagicMock()),
        patch("plugin.doc.visual_helpers.get_graphic_object_by_name", return_value=MagicMock()),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=exc_factory()),
    ):
        with pytest.raises(DocumentDisposedError):
            resolve_vision_image(ctx, doc, image_name)



@patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["en"])
@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_vision")
@patch("plugin.vision.vision_runner.resolve_vision_image")
def test_run_trusted_vision_builds_payload(mock_resolve, mock_run_vision, _mock_merge, _mock_locale):
    ctx = MagicMock()
    doc = MagicMock()
    mock_resolve.return_value = (MagicMock(), b"png")
    mock_run_vision.return_value = {"status": "ok", "helper": "extract_text", "full_text": "hi"}

    result = run_trusted_vision(ctx, doc, helper="extract_text", params={"quality": "fast"})

    assert result["full_text"] == "hi"
    assert mock_run_vision.call_args.args[1] == {"helper": "extract_text", "params": {"quality": "fast", "lang": "en"}}
    assert mock_run_vision.call_args.kwargs["context"] == {"source": "selection"}


def test_run_trusted_vision_rejects_unknown_helper():
    ctx = MagicMock()
    doc = MagicMock()
    with pytest.raises(ToolExecutionError) as exc:
        run_trusted_vision(ctx, doc, helper="not_real")
    assert exc.value.code == "VISION_ERROR"


@patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["en"])
@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_vision")
@patch("plugin.vision.vision_runner.resolve_vision_image")
def test_run_trusted_vision_passes_image_name_context(mock_resolve, mock_run_vision, _mock_merge, _mock_locale):
    ctx = MagicMock()
    doc = MagicMock()
    mock_resolve.return_value = (MagicMock(), b"png")
    mock_run_vision.return_value = {"status": "ok", "helper": "extract_text", "full_text": "hi"}

    run_trusted_vision(ctx, doc, helper="extract_text", params={"image_name": "Photo1"})

    assert mock_run_vision.call_args.args[1]["params"] == {"lang": "en"}
    assert mock_run_vision.call_args.kwargs["context"] == {"source": "graphic_name", "image_name": "Photo1"}


@patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["en"])
@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_vision")
@patch("plugin.vision.vision_runner.resolve_vision_image")
def test_run_trusted_vision_preserves_whitespace_in_image_name(mock_resolve, mock_run_vision, _mock_merge, _mock_locale):
    ctx = MagicMock()
    doc = MagicMock()
    mock_resolve.return_value = (MagicMock(), b"png")
    mock_run_vision.return_value = {"status": "ok", "helper": "extract_text", "full_text": "hi"}

    run_trusted_vision(ctx, doc, helper="extract_text", params={"image_name": " Photo1 "})

    assert mock_resolve.call_args.args[2] == " Photo1 "


@patch("plugin.vision.vision_runner.export_graphic_object_to_bytes")
@patch("plugin.doc.visual_helpers.get_graphic_object_by_name")
def test_resolve_vision_image_by_name(mock_get_obj, mock_export):
    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    mock_get_obj.return_value = graphic
    mock_export.return_value = b"named"

    assert resolve_vision_image(ctx, doc, "Photo1") == (graphic, b"named")


@patch("plugin.doc.visual_helpers.get_graphic_object_by_name")
def test_resolve_vision_image_raises_when_name_missing(mock_get_obj):
    ctx = MagicMock()
    doc = MagicMock()
    mock_get_obj.return_value = None
    with pytest.raises(ToolExecutionError) as exc:
        resolve_vision_image(ctx, doc, "Missing")
    assert exc.value.code == "IMAGE_NOT_FOUND"


@patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=RuntimeError("export crash"))
@patch("plugin.doc.visual_helpers.get_graphic_object_by_name")
def test_resolve_vision_image_raises_when_export_fails(mock_get_obj, mock_export):
    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    mock_get_obj.return_value = graphic
    with pytest.raises(ToolExecutionError) as exc:
        resolve_vision_image(ctx, doc, "Photo1")
    assert exc.value.code == "IMAGE_EXPORT_FAILED"
    assert "export crash" in str(exc.value)


@patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", return_value=None)
@patch("plugin.doc.visual_helpers.get_graphic_object_by_name")
def test_resolve_vision_image_raises_when_export_returns_none(mock_get_obj, mock_export):
    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    mock_get_obj.return_value = graphic
    with pytest.raises(ToolExecutionError) as exc:
        resolve_vision_image(ctx, doc, "Photo1")
    assert exc.value.code == "IMAGE_NOT_FOUND"



@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.get_lo_locale", return_value="fr_FR")
@patch("plugin.vision.vision_runner.run_vision")
@patch("plugin.vision.vision_runner.resolve_vision_image")
def test_run_trusted_vision_resolves_lang_from_locale(mock_resolve, mock_run_vision, mock_get_lo_locale, _mock_merge):
    ctx = MagicMock()
    doc = MagicMock()
    graphic = MagicMock()
    graphic.getPropertyValue.return_value = None
    mock_resolve.return_value = (graphic, b"png")
    mock_run_vision.return_value = {"status": "ok", "helper": "extract_text", "full_text": "hi"}

    result = run_trusted_vision(ctx, doc, helper="extract_text", params={})

    assert result["full_text"] == "hi"
    assert mock_run_vision.call_args.args[1]["params"]["lang"] == "fr-FR"


def _fake_run_vision(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
    name = params["image_name"]
    return {
        "status": "ok",
        "helper": helper,
        "full_text": f"text-{name}",
        "html": f"<p>{name}</p>",
        "metrics": {"line_count": 1},
        "warnings": [],
    }


@pytest.mark.parametrize(
    ("names", "expected_full_text"),
    [
        pytest.param(["Img1", "Img2"], "text-Img1\n\ntext-Img2", id="forward_order"),
        pytest.param(["Img2", "Img1"], "text-Img2\n\ntext-Img1", id="reverse_order"),
    ],
)
@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_fake_run_vision)
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection")
def test_run_and_insert_vision_for_selection_loops_by_name(mock_pairs, mock_run, _mock_merge, names, expected_full_text):
    ctx = MagicMock()
    doc = MagicMock()
    mock_pairs.return_value = [(n, MagicMock()) for n in names]

    with patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as insert:
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_text", params={"quality": "fast"})

    assert result["status"] == "ok"
    assert result["images_processed"] == 2
    assert result["full_text"] == expected_full_text
    assert mock_run.call_count == 2
    assert mock_run.call_args_list[0].kwargs["params"] == {"quality": "fast", "image_name": names[0]}
    assert mock_run.call_args_list[1].kwargs["params"]["image_name"] == names[1]
    assert insert.call_count == 2
    for idx, name in enumerate(names):
        res_item = insert.call_args_list[idx].args[2]
        assert res_item["html"] == f"<p>{name}</p>"
        assert res_item["full_text"] == f"text-{name}"
        assert insert.call_args_list[idx].kwargs["params"]["image_name"] == name
        assert result["individual_results"][idx]["html"] == f"<p>{name}</p>"
        assert "images_processed" not in result["individual_results"][idx]
    assert "results" not in result
    assert len(result["individual_results"]) == 2


@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_trusted_vision")
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection")
def test_run_and_insert_vision_for_selection_image_name_short_circuits(mock_pairs, mock_run, _mock_merge):
    ctx = MagicMock()
    doc = MagicMock()
    mock_run.return_value = {
        "status": "ok",
        "helper": "extract_text",
        "full_text": "only",
        "html": "<p>only</p>",
        "metrics": {},
        "warnings": [],
    }

    with patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as insert:
        result = run_and_insert_vision_for_selection(
            ctx,
            doc,
            helper="extract_text",
            params={"image_name": "Photo1"},
            insert_into_document=True,
        )

    mock_pairs.assert_not_called()
    mock_run.assert_called_once()
    assert mock_run.call_args.kwargs["params"]["image_name"] == "Photo1"
    insert.assert_called_once()
    assert result["images_processed"] == 1
    assert "results" not in result
    assert len(result["individual_results"]) == 1
    assert result["individual_results"][0]["html"] == "<p>only</p>"
    assert result["individual_results"][0]["full_text"] == "only"
    assert "images_processed" not in result["individual_results"][0]


@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[])
def test_run_and_insert_vision_for_selection_no_images(mock_pairs, _mock_merge):
    ctx = MagicMock()
    doc = MagicMock()
    with pytest.raises(ToolExecutionError) as exc:
        run_and_insert_vision_for_selection(ctx, doc, helper="extract_text")
    assert exc.value.code == "NO_IMAGE_SELECTED"
    mock_pairs.assert_called_once()


@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_trusted_vision")
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection")
def test_run_and_insert_continues_past_failed_image(mock_pairs, mock_run, _mock_merge):
    ctx = MagicMock()
    doc = MagicMock()
    mock_pairs.return_value = [("Img1", MagicMock()), ("Img2", MagicMock()), ("Img3", MagicMock())]

    def _run(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        name = params["image_name"]
        if name == "Img2":
            return {"status": "error", "code": "VISION_ERROR", "helper": helper, "message": "boom"}
        return {"status": "ok", "helper": helper, "full_text": name, "html": f"<p>{name}</p>", "metrics": {}, "warnings": []}

    mock_run.side_effect = _run
    with patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as insert:
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_text")

    # A failed image is reported but does not block the rest: Img3 still runs and inserts.
    assert result["status"] == "error"
    assert result["code"] == "VISION_ERROR"
    assert "Img2" in result["message"] and "boom" in result["message"]
    assert "2 of 3" in result["message"]
    assert result["partial"] is True
    assert result["inserted"] is True
    assert result["images_processed"] == 2
    assert result["image_names"] == ["Img1", "Img3"]
    assert result["failed_image"] == "Img2"
    assert result["failed_images"] == ["Img2"]
    assert [c.kwargs["params"]["image_name"] for c in mock_run.call_args_list] == ["Img1", "Img2", "Img3"]
    assert [c.kwargs["params"]["image_name"] for c in insert.call_args_list] == ["Img1", "Img3"]
    assert [r["image_name"] for r in result["individual_results"]] == ["Img1", "Img3"]
    assert [r["discovered_index"] for r in result["individual_results"]] == [0, 2]


@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_vision", return_value={"status": "ok", "full_text": "t"})
@patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(MagicMock(), b"png"))
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())])
def test_cancel_reaches_run_vision(_mock_pairs, _mock_resolve, mock_run_vision, _mock_merge):
    """The tool's stop flag must reach the venv RPC; the UNO ctx carries none."""
    from plugin.framework.send_cancellation import SendCancellation

    ctx = MagicMock(spec=[])  # a UNO component context has no send_cancellation attribute
    scope = SendCancellation()
    with patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **k: fn(*a)), \
            patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["en"]), \
            patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)):
        run_and_insert_vision_for_selection(ctx, MagicMock(), helper="extract_text", cancel=scope)
    assert mock_run_vision.call_args.kwargs["cancel"] is scope


@patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {}))
@patch("plugin.vision.vision_runner.run_trusted_vision")
@patch("plugin.doc.visual_helpers.graphic_objects_in_selection")
def test_run_and_insert_single_image_failure_returns_its_error(mock_pairs, mock_run, _mock_merge):
    ctx = MagicMock()
    mock_pairs.return_value = [("Img1", MagicMock())]
    mock_run.return_value = {"status": "error", "code": "VISION_ERROR", "message": "boom"}
    with patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)) as insert:
        result = run_and_insert_vision_for_selection(ctx, MagicMock(), helper="extract_text")
    assert result["message"] == "boom"
    assert result["partial"] is False
    assert result["failed_image"] == "Img1"
    assert insert.call_count == 0


def test_run_trusted_vision_rejects_unimplemented_helper_before_export():
    with patch("plugin.vision.vision_runner.resolve_vision_image") as export, patch(
        "plugin.vision.vision_runner.run_vision"
    ) as rpc:
        with pytest.raises(ToolExecutionError) as exc:
            run_trusted_vision(MagicMock(), MagicMock(), helper="detect_objects")
    assert exc.value.code == "VISION_ERROR"
    assert "unknown helper" in str(exc.value).lower()
    export.assert_not_called()
    rpc.assert_not_called()


def _locale(language: str, country: str = "", variant: str = "") -> SimpleNamespace:
    return SimpleNamespace(Language=language, Country=country, Variant=variant)


def _doc_for_service(service: str) -> MagicMock:
    doc = MagicMock()
    doc.supportsService.side_effect = lambda svc: svc == service
    return doc


class _FakeParagraph:
    def __init__(self, text: str, props: dict[str, Any] | None = None, *, start_props: dict[str, Any] | None = None) -> None:
        self.text = text
        self.props = dict(props or {})
        self.start_props = dict(start_props) if start_props is not None else None


class _FakeWriterCursor:
    def __init__(self, paragraphs: list[_FakeParagraph], idx: int) -> None:
        self._paragraphs = paragraphs
        self._idx = idx
        self._collapsed = False

    def gotoStartOfParagraph(self, _expand: bool) -> bool:
        self._collapsed = True
        return True

    def gotoEndOfParagraph(self, expand: bool) -> bool:
        self._collapsed = not expand
        return True

    def gotoPreviousParagraph(self, _expand: bool) -> bool:
        if self._idx <= 0:
            return False
        self._idx -= 1
        self._collapsed = True
        return True

    def gotoNextParagraph(self, _expand: bool) -> bool:
        if self._idx >= len(self._paragraphs) - 1:
            return False
        self._idx += 1
        self._collapsed = True
        return True

    def collapseToStart(self) -> None:
        self._collapsed = True

    def getString(self) -> str:
        return self._paragraphs[self._idx].text

    def getPropertyValue(self, prop: str) -> Any:
        para = self._paragraphs[self._idx]
        source = para.start_props if (self._collapsed and para.start_props is not None) else para.props
        return source.get(prop)


def _writer_graphic_at(
    paragraphs: list[_FakeParagraph],
    anchor_idx: int,
    *,
    graphic_locale: Any = None,
) -> tuple[MagicMock, MagicMock]:
    doc = _doc_for_service("com.sun.star.text.TextDocument")
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = lambda _rng: _FakeWriterCursor(paragraphs, anchor_idx)
    anchor = MagicMock()
    anchor.getText.return_value = text_obj
    graphic = MagicMock()
    graphic.getAnchor.return_value = anchor
    graphic.getPropertyValue.side_effect = lambda prop: graphic_locale if prop == "CharLocale" else None
    return doc, graphic


def _resolved_locale(ctx: Any, doc: Any, graphic: Any) -> str:
    return _resolve_locale_candidates(ctx, doc, graphic)[0]


def test_resolve_locale_reraises_disposed_graphic():
    doc = _doc_for_service("com.sun.star.text.TextDocument")
    graphic = MagicMock()
    graphic.getAnchor.return_value = None
    graphic.getPropertyValue.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _resolved_locale(MagicMock(), doc, graphic)


def test_resolve_locale_reraises_disposed_anchor():
    doc = _doc_for_service("com.sun.star.text.TextDocument")
    graphic = MagicMock()
    graphic.getAnchor.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _resolved_locale(MagicMock(), doc, graphic)


def test_resolve_locale_runtime_exception_graphic_falls_back_to_ui_locale():
    class RuntimeException(Exception):
        pass

    doc = _doc_for_service("com.sun.star.text.TextDocument")
    graphic = MagicMock()
    graphic.getAnchor.return_value = None
    graphic.getPropertyValue.side_effect = RuntimeException("unexpected error")
    with patch("plugin.vision.vision_runner.get_lo_locale", return_value="en_US"):
        res = _resolved_locale(MagicMock(), doc, graphic)
    assert res == "en-US"


def test_named_image_locale_ignores_other_selection():
    ctx = MagicMock()
    doc = _doc_for_service("com.sun.star.text.TextDocument")
    graphic = MagicMock()
    graphic.getAnchor.return_value = None
    graphic.getPropertyValue.side_effect = lambda prop: _locale("fr", "FR") if prop == "CharLocale" else None
    doc.CurrentController.Selection.getPropertyValue.return_value = _locale("de", "DE")

    with patch("plugin.doc.visual_helpers.get_graphic_object_by_name", return_value=graphic) as mock_get_obj, \
            patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})), \
            patch("plugin.vision.vision_runner.run_vision") as mock_run_vision, \
            patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", return_value=b"png"):
        mock_run_vision.return_value = {"status": "ok", "helper": "extract_text", "full_text": "hi"}
        run_trusted_vision(ctx, doc, helper="extract_text", params={"image_name": "Photo1"})

    mock_get_obj.assert_called_once_with(doc, "Photo1")
    assert mock_run_vision.call_args[0][1]["params"]["lang"] == "fr-FR"


def test_named_image_without_char_locale_uses_ui_locale_not_selection():
    ctx = MagicMock()
    doc = _doc_for_service("com.sun.star.text.TextDocument")
    graphic = MagicMock()
    graphic.getAnchor.return_value = None
    graphic.getPropertyValue.return_value = None
    doc.CurrentController.Selection.getPropertyValue.return_value = _locale("de", "DE")

    with patch("plugin.doc.visual_helpers.get_graphic_object_by_name", return_value=graphic) as mock_get_obj, \
            patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})), \
            patch("plugin.vision.vision_runner.run_vision") as mock_run_vision, \
            patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", return_value=b"png"), \
            patch("plugin.vision.vision_runner.get_lo_locale", return_value="en_US"):
        mock_run_vision.return_value = {"status": "ok", "helper": "extract_text", "full_text": "hi"}
        run_trusted_vision(ctx, doc, helper="extract_text", params={"image_name": "Photo1"})

    mock_get_obj.assert_called_once_with(doc, "Photo1")
    assert mock_run_vision.call_args[0][1]["params"]["lang"] == "en-US"


@pytest.mark.parametrize(
    ("char_locale", "lo_locale", "expected"),
    [
        (_locale("zh", "TW"), "en_US", "zh-TW"),
        (_locale("de", "AT"), "en_US", "de-AT"),
        (_locale("ja"), "en_US", "ja"),
        (_locale("qlt", "TW", "zh-Hant-TW"), "en_US", "zh-Hant-TW"),
        (_locale("zxx"), "fr_FR", "fr-FR"),
        (_locale("und"), "de_DE", "de-DE"),
        (None, "zh_TW", "zh-TW"),
        (None, "ja", "ja"),
        (None, "", "en"),
    ],
)
def test_resolve_locale_keeps_region_and_fallbacks(char_locale, lo_locale, expected):
    doc = _doc_for_service("com.sun.star.text.TextDocument")
    graphic = MagicMock()
    graphic.getAnchor.return_value = None
    graphic.getPropertyValue.return_value = char_locale
    with patch("plugin.vision.vision_runner.get_lo_locale", return_value=lo_locale):
        assert _resolved_locale(MagicMock(), doc, graphic) == expected


def test_writer_anchor_paragraph_locale_beats_graphic_and_stale_params_lang():
    ctx = MagicMock()
    doc, graphic = _writer_graphic_at(
        [_FakeParagraph("Ceci est un rapport en français.", {"CharLocale": _locale("fr", "FR")})],
        anchor_idx=0,
        graphic_locale=_locale("en", "US"),
    )
    with (
        patch("plugin.framework.config.get_config", side_effect=lambda k: "es" if k == "vision.lang" else None),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(graphic, b"png")),
        patch("plugin.vision.vision_runner.run_vision", return_value={"status": "ok", "helper": "extract_text"}) as mock_run,
    ):
        run_trusted_vision(ctx, doc, helper="extract_text", params={"lang": "de"})

    assert mock_run.call_args.args[1]["params"]["lang"] == "fr-FR"


def test_writer_empty_anchor_paragraph_uses_prev_then_next_paragraph():
    # Previous paragraph wins when anchor paragraph is image-only.
    doc, graphic = _writer_graphic_at(
        [
            _FakeParagraph("Österreichischer Bericht", {"CharLocale": _locale("de", "AT")}),
            _FakeParagraph("", {"CharLocale": _locale("en", "US")}),
            _FakeParagraph("Texto en español", {"CharLocale": _locale("es", "ES")}),
        ],
        anchor_idx=1,
        graphic_locale=_locale("en", "US"),
    )
    assert _resolved_locale(MagicMock(), doc, graphic) == "de-AT"

    # When anchor and previous paragraphs are empty or unknown, next paragraph is used.
    doc2, graphic2 = _writer_graphic_at(
        [
            _FakeParagraph("Ignored", {"CharLocale": _locale("zxx"), "CharLocaleAsian": _locale("zh", "CN")}),
            _FakeParagraph("", {"CharLocale": _locale("en", "US")}),
            _FakeParagraph("繁體中文說明", {"CharLocale": _locale("en", "US"), "CharLocaleAsian": _locale("zh", "TW")}),
        ],
        anchor_idx=1,
        graphic_locale=_locale("en", "US"),
    )
    assert _resolved_locale(MagicMock(), doc2, graphic2) == "zh-TW"


def test_writer_complex_script_and_mixed_locale_paragraph():
    doc_ar, graphic_ar = _writer_graphic_at(
        [_FakeParagraph("مرحبا بالعالم", {"CharLocale": _locale("en", "US"), "CharLocaleComplex": _locale("ar", "SA")})],
        anchor_idx=0,
    )
    assert _resolved_locale(MagicMock(), doc_ar, graphic_ar) == "ar-SA"

    doc_mixed, graphic_mixed = _writer_graphic_at(
        [_FakeParagraph("Bonjour Hello", {"CharLocale": None}, start_props={"CharLocale": _locale("fr", "FR")})],
        anchor_idx=0,
    )
    assert _resolved_locale(MagicMock(), doc_mixed, graphic_mixed) == "fr-FR"


@pytest.mark.parametrize(
    ("text", "complex_locale", "expected"),
    [
        ("ສະບາຍດີ", _locale("lo", "LA"), "lo-LA"),
        ("ሰላም ልዑል", _locale("am", "ET"), "am-ET"),
        ("ᠮᠣᠩᠭᠣᠯ", _locale("mn", "CN"), "mn-CN"),
    ],
)
def test_writer_lao_ethiopic_mongolian_select_char_locale_complex(text, complex_locale, expected):
    doc, graphic = _writer_graphic_at(
        [_FakeParagraph(text, {"CharLocale": _locale("en", "US"), "CharLocaleComplex": complex_locale})],
        anchor_idx=0,
    )
    assert _resolved_locale(MagicMock(), doc, graphic) == expected


def test_calc_anchor_cell_locale_beats_graphic_locale():
    doc = _doc_for_service("com.sun.star.sheet.SpreadsheetDocument")
    cell = MagicMock()
    cell.getString.return_value = "繁體中文表格"
    cell.getPropertyValue.side_effect = lambda prop: (
        _locale("zh", "TW") if prop == "CharLocaleAsian" else _locale("en", "US") if prop == "CharLocale" else None
    )
    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda prop: (
        cell if prop == "Anchor" else _locale("en", "US") if prop == "CharLocale" else None
    )
    assert _resolved_locale(MagicMock(), doc, graphic) == "zh-TW"


def test_calc_empty_anchor_cell_falls_through_to_ui_locale():
    doc = _doc_for_service("com.sun.star.sheet.SpreadsheetDocument")
    empty_cell = MagicMock()
    empty_cell.getString.return_value = ""
    empty_cell.getPropertyValue.side_effect = lambda prop: _locale("en", "US") if prop == "CharLocale" else None
    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda prop: empty_cell if prop == "Anchor" else None
    with patch("plugin.vision.vision_runner.get_lo_locale", return_value="zh_TW"):
        assert _resolved_locale(MagicMock(), doc, graphic) == "zh-TW"


def test_draw_nearby_shape_cursor_locale_beats_graphic_locale():
    doc = _doc_for_service("com.sun.star.presentation.PresentationDocument")
    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda prop: _locale("en", "US") if prop == "CharLocale" else None

    text_cursor = MagicMock()
    text_cursor.getString.return_value = "Texto de la diapositiva"
    text_cursor.getPropertyValue.side_effect = lambda prop: _locale("es", "ES") if prop == "CharLocale" else None

    text_shape = MagicMock()
    text_shape.getString.return_value = "Texto de la diapositiva"
    text_shape.createTextCursor.return_value = text_cursor
    text_shape.getPropertyValue.side_effect = lambda prop: _locale("en", "US") if prop == "CharLocale" else None

    page = MagicMock()
    shapes = [graphic, text_shape]
    page.getCount.return_value = len(shapes)
    page.getByIndex.side_effect = lambda idx: shapes[idx]
    graphic.getParent.return_value = page

    assert _resolved_locale(MagicMock(), doc, graphic) == "es-ES"


def test_run_trusted_vision_steps_down_on_unsupported_language():
    ctx = MagicMock()
    doc, graphic = _writer_graphic_at(
        [_FakeParagraph("ქართული ტექსტი", {"CharLocale": _locale("ka", "GE")})],
        anchor_idx=0,
    )
    seen_langs: list[str] = []

    def fake_run_vision(_ctx, spec, _png, **_kwargs):
        lang = spec["params"]["lang"]
        seen_langs.append(lang)
        if lang == "ka-GE":
            return {"status": "error", "code": "OCR_LANGUAGE_UNSUPPORTED", "message": "unsupported ka-GE"}
        return {"status": "ok", "helper": "extract_text", "full_text": "Hello", "warnings": []}

    with (
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(graphic, b"png")),
        patch("plugin.vision.vision_runner.get_lo_locale", return_value=""),
        patch("plugin.vision.vision_runner.run_vision", side_effect=fake_run_vision),
    ):
        result = run_trusted_vision(ctx, doc, helper="extract_text")

    assert seen_langs == ["ka-GE", "en"]
    assert result["status"] == "ok"
    assert "ka-GE" in result["message"] and "en" in result["message"]
    assert any("ka-GE" in str(w) and "en" in str(w) for w in result["warnings"])


def test_run_trusted_vision_steps_down_to_ui_locale_then_en():
    ctx = MagicMock()
    doc, graphic = _writer_graphic_at(
        [_FakeParagraph("ქართული ტექსტი", {"CharLocale": _locale("ka", "GE")})],
        anchor_idx=0,
    )
    seen_langs: list[str] = []

    def fake_run_vision(_ctx, spec, _png, **_kwargs):
        lang = spec["params"]["lang"]
        seen_langs.append(lang)
        if lang in ("ka-GE", "hy-AM"):
            return {"status": "error", "code": "OCR_LANGUAGE_UNSUPPORTED", "message": f"unsupported {lang}"}
        return {"status": "ok", "helper": "extract_text", "full_text": "Hello"}

    with (
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(graphic, b"png")),
        patch("plugin.vision.vision_runner.get_lo_locale", return_value="hy_AM"),
        patch("plugin.vision.vision_runner.run_vision", side_effect=fake_run_vision),
    ):
        result = run_trusted_vision(ctx, doc, helper="extract_text")

    assert seen_langs == ["ka-GE", "hy-AM", "en"]
    assert result["status"] == "ok"
    assert "ka-GE, hy-AM" in result["message"] and "en" in result["message"]


def test_run_trusted_vision_rejects_oversized_image_before_rpc():
    with patch("plugin.vision.vision_runner.VISION_IMAGE_MAX_BYTES", 4), patch(
        "plugin.vision.vision_runner.resolve_vision_image", return_value=(MagicMock(), b"12345")
    ), patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})), patch(
        "plugin.vision.vision_runner.run_vision"
    ) as rpc:
        with pytest.raises(ToolExecutionError) as exc:
            run_trusted_vision(MagicMock(), MagicMock(), helper="extract_text")
    assert exc.value.code == "IMAGE_TOO_LARGE"
    rpc.assert_not_called()


def test_run_trusted_vision_retries_jpeg_when_png_exceeds_limit():
    calls: list[tuple[bool, int | None]] = []

    def fake_export(_ctx, _obj, visible_only=False, jpeg_fallback_max_bytes=None):
        calls.append((visible_only, jpeg_fallback_max_bytes))
        return b"JPG"

    with (
        patch("plugin.vision.vision_runner.VISION_IMAGE_MAX_BYTES", 5),
        patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=MagicMock()),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=fake_export),
        patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["en"]),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.vision.vision_runner.run_vision", return_value={"status": "ok", "helper": "extract_text", "full_text": "hi"}) as rpc,
    ):
        result = run_trusted_vision(MagicMock(), MagicMock(), helper="extract_text")

    assert result["status"] == "ok"
    assert calls == [(True, 5)]
    assert rpc.call_args.args[2] == b"JPG"


def test_run_trusted_vision_rejects_when_png_and_jpeg_exceed_limit():
    calls: list[tuple[bool, int | None]] = []

    def fake_export(_ctx, _obj, visible_only=False, jpeg_fallback_max_bytes=None):
        calls.append((visible_only, jpeg_fallback_max_bytes))
        return b"J" * 8

    with (
        patch("plugin.vision.vision_runner.VISION_IMAGE_MAX_BYTES", 5),
        patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=MagicMock()),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=fake_export),
        patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["en"]),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.vision.vision_runner.run_vision") as rpc,
    ):
        with pytest.raises(ToolExecutionError) as exc:
            run_trusted_vision(MagicMock(), MagicMock(), helper="extract_text")

    assert exc.value.code == "IMAGE_TOO_LARGE"
    assert exc.value.details["size"] == 8
    assert calls == [(True, 5)]
    rpc.assert_not_called()


def test_export_graphic_object_retries_jpeg_once_without_rebaking():
    import urllib.request

    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    graphic = MagicMock()
    baked_graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=100, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()
    stored: list[tuple[Any, str]] = []
    seen_props: list[tuple[Any, ...]] = []

    def fake_store(stored_graphic, props):
        mime = props[1].Value
        stored.append((stored_graphic, mime))
        seen_props.append(props)
        path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
        with open(path, "wb") as fh:
            fh.write(b"P" * 10 if mime == "image/png" else b"JPG")

    gp.storeGraphic.side_effect = fake_store
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp

    with (
        patch("plugin.writer.images.image_tools.image_mark.bake", return_value=baked_graphic) as mock_bake,
        patch("uno.invoke", side_effect=lambda target, method, args: getattr(target, method)(*args)),
        patch("plugin.writer.images.image_tools.uno_any", side_effect=lambda type_name, value: (type_name, value)),
    ):
        data = export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=5)

    assert data == b"JPG"
    mock_bake.assert_called_once()
    assert stored == [(baked_graphic, "image/png"), (baked_graphic, "image/jpeg")]
    jpeg_props = {p.Name: p.Value for p in seen_props[1]}
    assert jpeg_props["FilterData"][0] == "[]com.sun.star.beans.PropertyValue"
    assert [(p.Name, p.Value) for p in jpeg_props["FilterData"][1]] == [("Quality", 85)]


def _jpeg_seg(marker: int, payload: bytes) -> bytes:
    return bytes((0xFF, marker)) + (len(payload) + 2).to_bytes(2, "big") + payload


def _fake_export_helper(payload: bytes) -> tuple[MagicMock, MagicMock]:
    remaining = [payload]

    def fake_read(_buf, size):
        if not remaining[0]:
            return 0, SimpleNamespace(value=b"")
        chunk, remaining[0] = remaining[0][:size], remaining[0][size:]
        return len(chunk), SimpleNamespace(value=chunk)

    stream = MagicMock()
    stream.readBytes.side_effect = fake_read
    helper = MagicMock()
    helper.createInputStream.return_value = stream
    return helper, stream


def test_export_graphic_object_passes_through_original_bytes():
    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    original_bytes = b"\xff\xd8" + _jpeg_seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00") + b"\xff\xdaorig-scan"
    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
        "MimeType": "image/jpeg",
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=0, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()
    helper, stream = _fake_export_helper(original_bytes)
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp
    ctx.ServiceManager.createInstanceWithArgumentsAndContext.return_value = helper

    with patch("plugin.writer.images.image_tools.image_mark.bake") as mock_bake:
        data = export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=1024)

    assert data == original_bytes
    mock_bake.assert_not_called()
    gp.storeGraphic.assert_not_called()
    stream.closeInput.assert_called_once()
    helper.dispose.assert_called_once()


def test_export_graphic_object_strips_app1_and_app2_keeps_app0_app14_and_scan():
    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    app0 = _jpeg_seg(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    app1 = _jpeg_seg(0xE1, b"Exif\x00\x00fake-exif-dpi-and-orient")
    app2 = _jpeg_seg(0xE2, b"MPF\x00fake-mpo-index")
    app14 = _jpeg_seg(0xEE, b"Adobe\x00\x64\x00\x00\x00\x00\x00")
    scan = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00scan-payload\xff\xd9"
    raw = b"\xff\xd8" + app0 + app1 + app2 + app14 + scan

    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
        "MimeType": "image/jpeg",
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=0, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()
    helper, stream = _fake_export_helper(raw)
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp
    ctx.ServiceManager.createInstanceWithArgumentsAndContext.return_value = helper

    data = export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=1024)

    assert data == b"\xff\xd8" + app0 + app14 + scan
    gp.storeGraphic.assert_not_called()
    stream.closeInput.assert_called_once()
    helper.dispose.assert_called_once()


@pytest.mark.parametrize(
    "bad_jpeg",
    [
        pytest.param(b"\xff\xd8\x00\xe0\x00\x04xx\xff\xda", id="missing_0xff"),
        pytest.param(b"\xff\xd8\xff\xff\xe0\x00\x04xx\xff\xda", id="fill_byte"),
        pytest.param(b"\xff\xd8\xff\xe0\x00\x10short", id="truncated_segment"),
        pytest.param(b"\xff\xd8" + _jpeg_seg(0xE0, b"JFIF"), id="missing_sos"),
        pytest.param(b"\xff\xd8\xff\xe0\x00\x01\xff\xda", id="bad_length"),
        pytest.param(
            b"\xff\xd8" + _jpeg_seg(0xE0, b"JFIF\x00\x01\x01\x01\x01\x2c\x00\x00\x00\x00") + b"\xff\xda",
            id="jfif_one_zero_density",
        ),
    ],
)
def test_export_graphic_object_malformed_jpeg_falls_through_to_png(bad_jpeg):
    import urllib.request

    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
        "MimeType": "image/jpeg",
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=0, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()

    def fake_store(_stored_graphic, props):
        path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
        with open(path, "wb") as fh:
            fh.write(b"png-fallback")

    gp.storeGraphic.side_effect = fake_store
    helper, stream = _fake_export_helper(bad_jpeg)
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp
    ctx.ServiceManager.createInstanceWithArgumentsAndContext.return_value = helper

    data = export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=1024)

    assert data == b"png-fallback"
    assert gp.storeGraphic.call_args.args[1][1].Value == "image/png"
    stream.closeInput.assert_called_once()
    helper.dispose.assert_called_once()


def test_export_graphic_object_original_over_limit_falls_through_with_quality_85():
    import urllib.request

    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
        "MimeType": "image/jpeg",
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=0, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()
    seen_props: list[tuple[Any, ...]] = []

    def fake_store(_stored_graphic, props):
        mime = props[1].Value
        seen_props.append(props)
        path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
        with open(path, "wb") as fh:
            fh.write(b"P" * 10 if mime == "image/png" else b"J85")

    gp.storeGraphic.side_effect = fake_store
    helper, stream = _fake_export_helper(b"O" * 10)
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp
    ctx.ServiceManager.createInstanceWithArgumentsAndContext.return_value = helper

    with (
        patch("uno.invoke", side_effect=lambda target, method, args: getattr(target, method)(*args)),
        patch("plugin.writer.images.image_tools.uno_any", side_effect=lambda type_name, value: (type_name, value)),
    ):
        data = export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=5)

    assert data == b"J85"
    assert [p[1].Value for p in seen_props] == ["image/png", "image/jpeg"]
    jpeg_props = {p.Name: p.Value for p in seen_props[1]}
    assert jpeg_props["FilterData"][0] == "[]com.sun.star.beans.PropertyValue"
    assert [(p.Name, p.Value) for p in jpeg_props["FilterData"][1]] == [("Quality", 85)]
    stream.closeInput.assert_called_once()
    helper.dispose.assert_called_once()


def test_export_graphic_object_cropped_bakes_instead_of_passthrough():
    import urllib.request

    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    graphic = MagicMock()
    baked_graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
        "MimeType": "image/jpeg",
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=100, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()
    stored: list[tuple[Any, str]] = []
    seen_props: list[tuple[Any, ...]] = []

    def fake_store(stored_graphic, props):
        mime = props[1].Value
        stored.append((stored_graphic, mime))
        seen_props.append(props)
        path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
        with open(path, "wb") as fh:
            fh.write(b"baked-jpeg" if mime == "image/jpeg" else b"baked-png")

    gp.storeGraphic.side_effect = fake_store
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp

    with (
        patch("plugin.writer.images.image_tools.image_mark.bake", return_value=baked_graphic) as mock_bake,
        patch("uno.invoke", side_effect=lambda target, method, args: getattr(target, method)(*args)),
        patch("plugin.writer.images.image_tools.uno_any", side_effect=lambda type_name, value: (type_name, value)),
    ):
        data = export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=1024)

    assert data == b"baked-jpeg"
    mock_bake.assert_called_once()
    ctx.ServiceManager.createInstanceWithArgumentsAndContext.assert_not_called()
    assert stored == [(baked_graphic, "image/jpeg")]
    jpeg_props = {p.Name: p.Value for p in seen_props[0]}
    assert jpeg_props["FilterData"][0] == "[]com.sun.star.beans.PropertyValue"
    assert [(p.Name, p.Value) for p in jpeg_props["FilterData"][1]] == [("Quality", 85)]


def test_export_graphic_object_cropped_png_exports_png():
    import urllib.request

    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    graphic = MagicMock()
    baked_graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
        "MimeType": "image/png",
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=100, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()
    stored: list[tuple[Any, str]] = []

    def fake_store(stored_graphic, props):
        mime = props[1].Value
        stored.append((stored_graphic, mime))
        path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
        with open(path, "wb") as fh:
            fh.write(b"baked-png")

    gp.storeGraphic.side_effect = fake_store
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp

    with patch("plugin.writer.images.image_tools.image_mark.bake", return_value=baked_graphic) as mock_bake:
        data = export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=1024)

    assert data == b"baked-png"
    mock_bake.assert_called_once()
    ctx.ServiceManager.createInstanceWithArgumentsAndContext.assert_not_called()
    assert stored == [(baked_graphic, "image/png")]


def test_export_graphic_object_flipped_or_unsupported_mime_skips_passthrough():
    import urllib.request

    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    def _run(*, mime: str, flipped: bool) -> tuple[bytes | None, MagicMock]:
        graphic = MagicMock()
        graphic.getPropertyValue.side_effect = lambda name: {
            "SizePixel": SimpleNamespace(Width=40, Height=20),
            "Size100thMM": SimpleNamespace(Width=1000, Height=500),
            "MimeType": mime,
        }[name]
        obj = MagicMock()
        obj.getPropertyValue.side_effect = lambda name: {
            "Graphic": graphic,
            "GraphicCrop": SimpleNamespace(Left=0, Top=0, Right=0, Bottom=0),
            "ActualSize": SimpleNamespace(Width=1000, Height=500),
            "VertMirrored": flipped,
        }.get(name, False)
        gp = MagicMock()

        def fake_store(_stored_graphic, props):
            path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
            with open(path, "wb") as fh:
                fh.write(b"png-export")

        gp.storeGraphic.side_effect = fake_store
        ctx = MagicMock()
        ctx.ServiceManager.createInstanceWithContext.return_value = gp
        return export_graphic_object_to_bytes(ctx, obj, visible_only=True, jpeg_fallback_max_bytes=1024), ctx

    data_flip, ctx_flip = _run(mime="image/jpeg", flipped=True)
    assert data_flip == b"png-export"
    ctx_flip.ServiceManager.createInstanceWithArgumentsAndContext.assert_not_called()

    for unsupported in ("image/png", "image/webp", "image/svg+xml"):
        data_other, ctx_other = _run(mime=unsupported, flipped=False)
        assert data_other == b"png-export"
        ctx_other.ServiceManager.createInstanceWithArgumentsAndContext.assert_not_called()


def test_export_graphic_object_bake_value_error_exports_full_graphic():
    import urllib.request

    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=1000, Height=500),
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=100, Top=0, Right=0, Bottom=0),
        "ActualSize": SimpleNamespace(Width=1000, Height=500),
    }.get(name, False)
    gp = MagicMock()

    def fake_store(_graphic, props):
        path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
        with open(path, "wb") as fh:
            fh.write(b"full")

    gp.storeGraphic.side_effect = fake_store
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp

    with patch(
        "plugin.writer.images.image_tools.image_mark.bake",
        side_effect=ValueError("Region exceeds maximum bake limit"),
    ) as mock_bake:
        data = export_graphic_object_to_bytes(ctx, obj, visible_only=True)

    assert data == b"full"
    mock_bake.assert_called_once()
    assert gp.storeGraphic.call_args.args[0] is graphic


def test_export_graphic_object_unmeasurable_crop_exports_full_graphic():
    from plugin.writer.images.image_tools import export_graphic_object_to_bytes

    graphic = MagicMock()
    graphic.getPropertyValue.side_effect = lambda name: {
        "SizePixel": SimpleNamespace(Width=40, Height=20),
        "Size100thMM": SimpleNamespace(Width=0, Height=0),
    }[name]
    obj = MagicMock()
    obj.getPropertyValue.side_effect = lambda name: {
        "Graphic": graphic,
        "GraphicCrop": SimpleNamespace(Left=100, Top=0, Right=0, Bottom=0),
        "ActualSize": None,
    }.get(name, False)
    gp = MagicMock()

    def fake_store(_graphic, props):
        import urllib.request

        path = urllib.request.url2pathname(props[0].Value.removeprefix("file://"))
        with open(path, "wb") as fh:
            fh.write(b"full")

    gp.storeGraphic.side_effect = fake_store
    ctx = MagicMock()
    ctx.ServiceManager.createInstanceWithContext.return_value = gp

    with patch("plugin.writer.images.image_tools.image_mark.bake") as mock_bake:
        data = export_graphic_object_to_bytes(ctx, obj, visible_only=True)

    assert data == b"full"
    mock_bake.assert_not_called()
    assert gp.storeGraphic.call_args.args[0] is graphic


def test_ocr_rpc_runs_outside_main_thread_marshal():
    depth = {"n": 0}
    seen: dict[str, int | None] = {"ocr": None, "export": None, "insert": None}

    def fake_exec(fn, *args, bound_scope=None, **kwargs):
        depth["n"] += 1
        try:
            return fn(*args, **kwargs)
        finally:
            depth["n"] -= 1

    def fake_run_vision(*args, **kwargs):
        seen["ocr"] = depth["n"]
        return {"status": "ok", "helper": "extract_structure", "full_text": "hi", "html": "<p>hi</p>", "warnings": [], "metrics": {}}

    def fake_export(*args, **kwargs):
        seen["export"] = depth["n"]
        return MagicMock(), b"png"

    def fake_insert(*args, **kwargs):
        seen["insert"] = depth["n"]
        return "inserted", False

    with patch("plugin.framework.queue_executor.main.call", side_effect=fake_exec), patch(
        "plugin.vision.vision_runner.run_vision", side_effect=fake_run_vision
    ), patch("plugin.vision.vision_runner.resolve_vision_image", side_effect=fake_export), patch(
        "plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})
    ), patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())]), patch(
        "plugin.vision.vision_egress.insert_vision_result", side_effect=fake_insert
    ):
        ctx = MagicMock()
        result = run_and_insert_vision_for_selection(ctx, MagicMock(), helper="extract_structure")

    assert result["status"] == "ok"
    assert seen["ocr"] == 0
    assert seen["export"] == 1
    assert seen["insert"] == 1


def test_vision_insert_marshaled_with_unscoped_scope():
    scopes_used: list[Any] = []

    def fake_exec(fn, *args, bound_scope=None, **kwargs):
        scopes_used.append(bound_scope)
        return fn(*args, **kwargs)

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=fake_exec),
        patch("plugin.vision.vision_runner.run_vision", return_value={"status": "ok", "full_text": "text"}),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(MagicMock(), b"png")),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())]),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)),
    ):
        ctx = MagicMock()
        result = run_and_insert_vision_for_selection(ctx, MagicMock(), helper="extract_structure")

    assert result["status"] == "ok"
    assert None in scopes_used


def test_stop_break_reports_partial_and_stopped():
    # Stop mid-run must set stopped/partial, truncate image_names to processed count, and report "Stopped after N of M images."
    from plugin.framework.send_cancellation import SendCancellation

    ctx = MagicMock()
    doc = MagicMock()
    mock_pairs = [("Img1", MagicMock()), ("Img2", MagicMock()), ("Img3", MagicMock())]
    scope = SendCancellation()

    def _run(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        name = params["image_name"]
        if name == "Img1":
            scope.cancel()
        return {"status": "ok", "helper": helper, "full_text": name, "html": f"<p>{name}</p>", "metrics": {}, "warnings": []}

    with (
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_run),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=mock_pairs),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_text", cancel=scope)

    assert result["status"] == "ok"
    assert result["stopped"] is True
    assert result["partial"] is True
    assert result["images_processed"] == 1
    assert result["image_names"] == ["Img1"]
    assert "Stopped after 1 of 3 images" in result["message"]


def test_send_cancelled_escapes_discovery_as_user_stopped():
    # SendCancelled during discovery must return USER_STOPPED, not a generic VISION_ERROR.
    from plugin.framework.send_cancellation import SendCancelled

    with patch("plugin.framework.queue_executor.main.call", side_effect=SendCancelled("cancel")):
        result = run_and_insert_vision_for_selection(MagicMock(), MagicMock(), helper="extract_text")

    assert result["status"] == "error"
    assert result["code"] == "USER_STOPPED"
    assert "Cancelled by user" in result["message"]


def test_run_and_insert_vision_multi_image_partial_failure_attaches_results():
    """When image N fails in a multi-image run, completed results for 1..N-1 are attached."""
    ctx = MagicMock()
    doc = MagicMock()

    call_count = [0]

    def fake_run_trusted(ctx, doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        call_count[0] += 1
        if call_count[0] == 1:
            return {"status": "ok", "helper": helper, "full_text": "text1", "html": "<p>1</p>"}
        return {"status": "error", "message": "OCR model crashed"}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock()), ("Img2", MagicMock())]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=fake_run_trusted),
    ):
        result = run_and_insert_vision_for_selection(
            ctx, doc, helper="extract_text", insert_into_document=False
        )

    assert result["status"] == "error"
    assert result["message"] == "OCR failed for Img2 (OCR model crashed); 1 of 2 images completed."
    assert result["failed_image"] == "Img2"
    assert result["images_processed"] == 1
    assert result["partial"] is True
    assert result["inserted"] is False
    assert len(result["individual_results"]) == 1
    assert result["individual_results"][0]["full_text"] == "text1"


def test_run_trusted_vision_calls_on_exported_with_sent_params():
    ctx = MagicMock()
    doc = MagicMock()
    events = []

    def hook(params, data):
        events.append(("hook", dict(params), data))

    def fake_run_vision(_ctx, spec, png_bytes, **kwargs):
        events.append(("run_vision", dict(spec["params"]), png_bytes))
        return {"status": "ok", "helper": spec["helper"]}

    with (
        patch("plugin.vision.vision_runner.merge_vision_params", return_value={"image_name": "Img1", "quality": "fast"}),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(MagicMock(), b"png-data")),
        patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["fr"]),
        patch("plugin.vision.vision_runner.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.vision.vision_runner.run_vision", side_effect=fake_run_vision),
    ):
        run_trusted_vision(ctx, doc, helper="extract_structure", on_exported=hook)

    assert len(events) == 2
    assert events[0][0] == "hook"
    assert events[1][0] == "run_vision"
    assert events[0][1]["lang"] == "fr"
    assert events[0][1]["quality"] == "fast"
    assert "image_name" not in events[0][1]
    assert events[0][2] == b"png-data"


def test_run_and_insert_vision_for_selection_forwards_on_exported():
    ctx = MagicMock()
    doc = MagicMock()
    hook = MagicMock()

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a, **kw)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())]),
        patch("plugin.vision.vision_runner.run_trusted_vision", return_value={"status": "ok", "helper": "extract_structure", "full_text": "ok", "html": "<p>ok</p>"}) as mock_run,
    ):
        run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=False, on_exported=hook)

    assert mock_run.call_args.kwargs["on_exported"] is hook


def test_run_and_insert_all_empty_reports_not_inserted():
    ctx = MagicMock()
    doc = MagicMock()
    empty_res = {"status": "ok", "helper": "extract_structure", "html": "<h1>img</h1><p></p>", "full_text": "", "tables": []}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())]),
        patch("plugin.vision.vision_runner.run_trusted_vision", return_value=empty_res),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "ok"
    assert result["inserted"] is False
    assert result["message"] == "OCR complete. No text detected."
    assert "text returned" not in result["message"].lower()


@pytest.mark.parametrize(
    ("outcomes", "expected_deleted", "expected_kept"),
    [
        (["image_deleted", "empty", "image_kept"], ["Img1"], ["Img3"]),
        (["inserted", "empty", "image_kept"], [], ["Img3"]),
        (["image_deleted", "empty", "inserted"], ["Img1"], []),
    ],
)
def test_run_and_insert_tracks_deleted_images(outcomes, expected_deleted, expected_kept):
    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2", "Img3"]

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_fake_run_vision),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=[(o, False) for o in outcomes]),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "ok"
    if expected_deleted:
        assert result["deleted_images"] == expected_deleted
    else:
        assert "deleted_images" not in result
    if expected_kept:
        assert result["kept_images_delete_not_trackable"] == expected_kept
    else:
        assert "kept_images_delete_not_trackable" not in result


@pytest.mark.parametrize(
    ("outcome", "expected_key"),
    [
        ("image_deleted", "deleted_images"),
        ("image_kept", "kept_images_delete_not_trackable"),
    ],
)
def test_run_and_insert_partial_failure_preserves_deleted_images(outcome, expected_key):
    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2"]

    def _run(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        if params["image_name"] == "Img2":
            return {"status": "error", "code": "VISION_ERROR", "helper": helper, "message": "boom"}
        return _fake_run_vision(_ctx, _doc, helper=helper, params=params, cancel=cancel, on_exported=on_exported)

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_run),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=(outcome, False)),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "error"
    assert result["partial"] is True
    assert result[expected_key] == ["Img1"]


@pytest.mark.parametrize(
    ("outcome", "expected_key"),
    [
        ("image_deleted", "deleted_images"),
        ("image_kept", "kept_images_delete_not_trackable"),
    ],
)
def test_run_and_insert_cancelled_after_delete_preserves_deleted_images(outcome, expected_key):
    from plugin.framework.send_cancellation import SendCancelled

    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2"]

    def _run(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        if params["image_name"] == "Img2":
            raise SendCancelled("cancelled")
        return _fake_run_vision(_ctx, _doc, helper=helper, params=params, cancel=cancel, on_exported=on_exported)

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_run),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=(outcome, False)),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "error"
    assert result["code"] == "USER_STOPPED"
    assert result["partial"] is True
    assert result[expected_key] == ["Img1"]


@pytest.mark.parametrize(
    ("fail_at", "error"),
    [
        ("ocr", ToolExecutionError("Image 'Img2' not found.", code="IMAGE_NOT_FOUND")),
        ("insert", ToolExecutionError("Image 'Img2' not found.", code="IMAGE_NOT_FOUND")),
        ("insert", CalcError("Sheet 'S' is protected.", code="CELLS_PROTECTED")),
    ],
)
def test_run_and_insert_tool_error_on_second_of_three_continues_and_returns_partial(fail_at, error):
    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2", "Img3"]

    def _run(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        if fail_at == "ocr" and params["image_name"] == "Img2":
            raise error
        return _fake_run_vision(_ctx, _doc, helper=helper, params=params, cancel=cancel, on_exported=on_exported)

    def _insert(_ctx, _doc, res, *, params=None, graphic=None):
        if fail_at == "insert" and (params or {}).get("image_name") == "Img2":
            raise error
        return "inserted", False

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_run),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=_insert),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "error"
    assert result["code"] == error.code
    assert result["partial"] is True
    assert result["images_processed"] == 2
    assert result["image_names"] == ["Img1", "Img3"]
    assert result["failed_image"] == "Img2"
    assert result["failed_images"] == ["Img2"]
    assert result["inserted"] is True


def test_run_and_insert_first_deleted_then_second_insert_raises_preserves_deleted():
    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2"]

    def _insert(_ctx, _doc, res, *, params=None, graphic=None):
        if (params or {}).get("image_name") == "Img2":
            raise ToolExecutionError("Image 'Img2' not found.", code="IMAGE_NOT_FOUND")
        return "image_deleted", False

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_fake_run_vision),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=_insert),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "error"
    assert result["partial"] is True
    assert result["deleted_images"] == ["Img1"]


def test_run_and_insert_unexpected_exception_stops_after_first_or_raises_when_empty():
    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2", "Img3"]
    seen: list[str] = []

    def _run_second_boom(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        seen.append(params["image_name"])
        if params["image_name"] == "Img2":
            raise RuntimeError("boom")
        return _fake_run_vision(_ctx, _doc, helper=helper, params=params, cancel=cancel, on_exported=on_exported)

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_run_second_boom),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert seen == ["Img1", "Img2"]
    assert result["status"] == "error"
    assert result["code"] == "VISION_ERROR"
    assert result["partial"] is True
    assert result["images_processed"] == 1
    assert result["image_names"] == ["Img1"]

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=RuntimeError("first boom")),
    ):
        with pytest.raises(RuntimeError, match="first boom"):
            run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)


def test_run_and_insert_disposed_exception_raises_document_disposed():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=DisposedException("disposed")),
    ):
        with pytest.raises(DocumentDisposedError):
            run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)


def test_run_and_insert_disposed_during_export_ends_the_run():
    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2"]

    def _export(_ctx, graphic_obj, **_kwargs):
        if graphic_obj is second_graphic:
            raise DisposedException("closed")
        return b"png"

    first_graphic = MagicMock()
    second_graphic = MagicMock()
    graphics = {"Img1": first_graphic, "Img2": second_graphic}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, graphics[n]) for n in names]),
        patch("plugin.doc.visual_helpers.get_graphic_object_by_name", side_effect=lambda _doc, name: graphics[name]),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p=None: dict(p or {})),
        patch("plugin.vision.vision_runner._resolve_locale_candidates", return_value=["en"]),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=_export),
        patch("plugin.vision.vision_runner.run_vision", return_value={"status": "ok", "helper": "extract_structure", "full_text": "ok", "html": "<p>ok</p>"}),
    ):
        with pytest.raises(DocumentDisposedError):
            run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=False)


def test_run_and_insert_cancelled_after_failure_lists_completed_image_names():
    from plugin.framework.send_cancellation import SendCancelled

    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2", "Img3"]

    def _run(_ctx, _doc, *, helper, params, cancel=None, on_exported=None, graphic=None):
        if params["image_name"] == "Img1":
            raise ToolExecutionError("missing", code="IMAGE_NOT_FOUND")
        if params["image_name"] == "Img3":
            raise SendCancelled("cancelled")
        return _fake_run_vision(_ctx, _doc, helper=helper, params=params, cancel=cancel, on_exported=on_exported)

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_run),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", False)),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "error"
    assert result["code"] == "USER_STOPPED"
    assert result["image_names"] == ["Img2"]


def test_run_and_insert_worker_timeout_stops_or_raises_via_real_rpc():
    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2", "Img3"]
    attempts: list[str] = []

    def fake_venv_timeout(*, data, **_kwargs):
        attempts.append(data["context"]["image_name"])
        return {"status": "error", "code": "VENV_TIMEOUT", "message": "Timed out"}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p=None: dict(p or {})),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(MagicMock(), b"png")),
        patch("plugin.scripting.trusted_rpc.run_code_in_user_venv", side_effect=fake_venv_timeout),
    ):
        with pytest.raises(ToolExecutionError, match="Timed out"):
            run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=False)

    assert attempts == ["Img1"]

    attempts.clear()

    def fake_venv_second_timeout(*, data, **_kwargs):
        img = data["context"]["image_name"]
        attempts.append(img)
        if img == "Img2":
            return {"status": "error", "code": "VENV_TIMEOUT", "message": "Timed out"}
        return {"status": "ok", "result": {"status": "ok", "helper": "extract_structure", "html": "<p>ok</p>", "full_text": "ok"}}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p=None: dict(p or {})),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(MagicMock(), b"png")),
        patch("plugin.scripting.trusted_rpc.run_code_in_user_venv", side_effect=fake_venv_second_timeout),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=False)

    assert attempts == ["Img1", "Img2"]
    assert result["status"] == "error"
    assert result["partial"] is True
    assert result["images_processed"] == 1
    assert result["image_names"] == ["Img1"]
    assert result["failed_image"] == "Img2"


def test_run_and_insert_worker_cancelled_returns_stopped_without_failed_image():
    from plugin.framework.send_cancellation import SendCancellation

    ctx = MagicMock()
    doc = MagicMock()
    names = ["Img1", "Img2", "Img3"]
    scope = SendCancellation()

    def fake_venv_cancel_second(*, data, **_kwargs):
        img = data["context"]["image_name"]
        if img == "Img2":
            scope.cancel()
            return {"status": "error", "code": "CANCELLED", "message": "Python worker stopped by user."}
        return {"status": "ok", "result": {"status": "ok", "helper": "extract_structure", "html": "<p>ok</p>", "full_text": "ok"}}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(n, MagicMock()) for n in names]),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p=None: dict(p or {})),
        patch("plugin.vision.vision_runner.resolve_vision_image", return_value=(MagicMock(), b"png")),
        patch("plugin.scripting.trusted_rpc.run_code_in_user_venv", side_effect=fake_venv_cancel_second),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=False, cancel=scope)

    assert result["status"] == "ok"
    assert result["stopped"] is True
    assert result["partial"] is True
    assert result["images_processed"] == 1
    assert "failed_image" not in result
    assert "failed_images" not in result


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: DisposedException("SwXTextDocument not valid"),
        lambda: DocumentDisposedError("closed"),
    ],
)
def test_run_trusted_vision_closed_document_raises_document_disposed(exc_factory):
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.doc.visual_helpers.get_graphic_object_by_name", side_effect=exc_factory()),
        patch("plugin.vision.vision_runner.run_vision") as mock_run_vision,
    ):
        with pytest.raises(DocumentDisposedError):
            run_trusted_vision(ctx, doc, helper="extract_text", params={"image_name": "Img1"})
    mock_run_vision.assert_not_called()


def test_run_trusted_vision_lookup_error_keeps_its_type():
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch(
            "plugin.doc.visual_helpers.get_graphic_object_by_name",
            side_effect=AmbiguousGraphicNameError("Several objects named 'Img1'"),
        ),
        patch("plugin.vision.vision_runner.run_vision") as mock_run_vision,
    ):
        with pytest.raises(AmbiguousGraphicNameError, match="Several objects named 'Img1'"):
            run_trusted_vision(ctx, doc, helper="extract_text", params={"image_name": "Img1"})
    mock_run_vision.assert_not_called()


@pytest.mark.parametrize(
    ("export_patch", "expected_code", "expected_substr"),
    [
        ({"return_value": None}, "NO_IMAGE_SELECTED", None),
        (
            {"side_effect": RuntimeError("boom")},
            "IMAGE_EXPORT_FAILED",
            "Could not export the selected image: boom",
        ),
    ],
    ids=["export_returns_none", "export_raises"],
)
def test_run_trusted_vision_selected_image_errors_do_not_name_an_empty_image(
    export_patch, expected_code, expected_substr
):
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda params: dict(params or {})),
        patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=MagicMock()),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", **export_patch),
        patch("plugin.vision.vision_runner.run_vision") as mock_run_vision,
    ):
        with pytest.raises(ToolExecutionError) as exc:
            run_trusted_vision(ctx, doc, helper="extract_text", params={})
    assert exc.value.code == expected_code
    assert "''" not in str(exc.value)
    if expected_substr is not None:
        assert expected_substr in str(exc.value)
    mock_run_vision.assert_not_called()


@pytest.mark.parametrize(
    ("params", "lookup_target", "expected_code"),
    [
        ({}, "plugin.doc.visual_helpers.selected_graphic_object", "NO_IMAGE_SELECTED"),
        ({"image_name": "Missing"}, "plugin.doc.visual_helpers.get_graphic_object_by_name", "IMAGE_NOT_FOUND"),
    ],
    ids=["selection_miss", "named_miss"],
)
def test_run_trusted_vision_looks_up_a_missing_image_once(params, lookup_target, expected_code):
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p: dict(p or {})),
        patch(lookup_target, return_value=None) as mock_lookup,
        patch("plugin.vision.vision_runner.run_vision") as mock_run_vision,
    ):
        with pytest.raises(ToolExecutionError) as exc:
            run_trusted_vision(ctx, doc, helper="extract_text", params=params)
    assert exc.value.code == expected_code
    assert mock_lookup.call_count == 1
    mock_run_vision.assert_not_called()


@pytest.mark.parametrize("img_name", ["", "Img1"])
def test_run_and_insert_keeps_shape_across_selection_change(img_name):
    import json

    ctx = MagicMock()
    doc = MagicMock()
    shape_a = MagicMock()
    shape_b = MagicMock()
    exported_objs: list[Any] = []
    inserted_graphics: list[Any] = []

    def fake_export(_ctx, obj, **_kwargs):
        exported_objs.append(obj)
        return b"\x89PNG\r\n\x1a\n"

    def fake_insert(_ctx, _doc, _res, *, params=None, graphic=None):
        del params
        inserted_graphics.append(graphic)
        return "inserted", False

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.vision.vision_runner.is_writer", return_value=False),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p: dict(p or {})),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[(img_name, shape_a)]),
        patch("plugin.doc.visual_helpers.get_graphic_object_by_name", side_effect=AmbiguousGraphicNameError("dup")),
        patch("plugin.doc.visual_helpers.selected_graphic_object", return_value=shape_b),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=fake_export),
        patch("plugin.vision.vision_runner.get_lo_locale", return_value="en-US"),
        patch(
            "plugin.vision.vision_runner.run_vision",
            return_value={"status": "ok", "helper": "extract_structure", "full_text": "hi", "html": "<p>hi</p>"},
        ),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=fake_insert),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert exported_objs == [shape_a]
    assert inserted_graphics == [shape_a]
    assert json.loads(json.dumps(result))["status"] == "ok"


def test_run_and_insert_writer_named_image_passes_none_graphic_and_looks_up_by_name():
    ctx = MagicMock()
    doc = MagicMock()
    shape_named = MagicMock()
    shape_sel = MagicMock()
    exported_objs: list[Any] = []
    inserted_graphics: list[Any] = []

    def fake_export(_ctx, obj, **_kwargs):
        exported_objs.append(obj)
        return b"\x89PNG\r\n\x1a\n"

    def fake_insert(_ctx, _doc, _res, *, params=None, graphic=None):
        del params
        inserted_graphics.append(graphic)
        return "inserted", False

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.vision.vision_runner.is_writer", return_value=True),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p: dict(p or {})),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", shape_sel)]),
        patch("plugin.doc.visual_helpers.get_graphic_object_by_name", return_value=shape_named) as mock_by_name,
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", side_effect=fake_export),
        patch("plugin.vision.vision_runner.get_lo_locale", return_value="en-US"),
        patch(
            "plugin.vision.vision_runner.run_vision",
            return_value={"status": "ok", "helper": "extract_structure", "full_text": "hi", "html": "<p>hi</p>"},
        ),
        patch("plugin.vision.vision_egress.insert_vision_result", side_effect=fake_insert),
    ):
        run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    mock_by_name.assert_called_once_with(doc, "Img1")
    assert exported_objs == [shape_named]
    assert inserted_graphics == [None]


@pytest.mark.parametrize("img_name", ["", "Img1"])
def test_run_trusted_vision_kept_shape_closed_doc_raises_disposed(img_name):
    ctx = MagicMock()
    doc = MagicMock()
    doc.getURL.side_effect = DisposedException("closed")
    kept_shape = MagicMock()

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.vision.vision_runner.merge_vision_params", side_effect=lambda p: dict(p or {})),
        patch("plugin.vision.vision_runner.export_graphic_object_to_bytes", return_value=None),
        patch("plugin.vision.vision_runner.run_vision") as mock_run_vision,
    ):
        with pytest.raises(DocumentDisposedError):
            run_trusted_vision(ctx, doc, helper="extract_text", params={"image_name": img_name}, graphic=kept_shape)

    mock_run_vision.assert_not_called()


@pytest.mark.parametrize("recorded", [True, False])
def test_run_and_insert_sets_recorded_only_when_insert_recorded(recorded):
    ctx = MagicMock()
    doc = MagicMock()
    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch("plugin.doc.visual_helpers.graphic_objects_in_selection", return_value=[("Img1", MagicMock())]),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_fake_run_vision),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", recorded)),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "ok"
    if recorded:
        assert result["recorded"] is True
    else:
        assert "recorded" not in result


@pytest.mark.parametrize("end_kind", ["failure", "cancelled"])
def test_run_and_insert_partial_end_preserves_recorded(end_kind):
    from plugin.framework.send_cancellation import SendCancelled

    ctx = MagicMock()
    doc = MagicMock()
    calls = 0

    def _run_side_effect(*_args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _fake_run_vision(*_args, **kwargs)
        if end_kind == "cancelled":
            raise SendCancelled("cancelled")
        return {"status": "error", "code": "VISION_ERROR", "message": "second failed"}

    with (
        patch("plugin.framework.queue_executor.main.call", side_effect=lambda fn, *a, **kw: fn(*a)),
        patch(
            "plugin.doc.visual_helpers.graphic_objects_in_selection",
            return_value=[("Img1", MagicMock()), ("Img2", MagicMock())],
        ),
        patch("plugin.vision.vision_runner.run_trusted_vision", side_effect=_run_side_effect),
        patch("plugin.vision.vision_egress.insert_vision_result", return_value=("inserted", True)),
    ):
        result = run_and_insert_vision_for_selection(ctx, doc, helper="extract_structure", insert_into_document=True)

    assert result["status"] == "error"
    assert result["partial"] is True
    assert result["recorded"] is True
