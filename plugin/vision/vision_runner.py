# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared trusted vision execution (graphic export + venv RPC) for Run Python Script, OCR Settings Preview/Run, and image_extract_structure across Writer, Calc, Draw, and Impress."""

from __future__ import annotations

import logging
from typing import Any, Callable

from dataclasses import dataclass, field

from plugin.framework.doc_type import is_calc, is_draw, is_writer
from plugin.doc import visual_helpers
from plugin.framework.errors import CalcError, ToolExecutionError, reraise_if_disposed, uno_read, user_stopped_payload
from plugin.framework.i18n import _, get_lo_locale
from plugin.framework.queue_executor import main
from plugin.framework.send_cancellation import SendCancellation, SendCancelled, is_cancelled
from plugin.scripting.client import run_vision
from plugin.scripting.helper_domain import ScriptFacts
from plugin.vision import vision_egress
from plugin.vision.vision_common import (
    HELPER_NAMES,
    VISION_IMAGE_MAX_BYTES,
    error_result,
    merge_vision_params,
    neutral_ocr_image_bytes,
)
from plugin.writer.images.image_tools import export_graphic_object_to_bytes

log = logging.getLogger(__name__)


def supports_vision_manual(doc: Any) -> bool:
    """True when Run Python Script should expose Vision Helpers for *doc*."""
    if doc is None:
        return False
    return is_writer(doc) or is_calc(doc) or is_draw(doc)


def extract_vision_insert_kwargs(ctx: Any, code: str) -> dict[str, Any]:
    """Extract vision insertion kwargs (merged params) from script code."""
    call_spec = ScriptFacts.from_source(code).first_run_spec("run_vision") or {}
    raw_params = call_spec.get("params") if isinstance(call_spec.get("params"), dict) else None
    return {"params": merge_vision_params(raw_params)}


def discover_vision_images(doc: Any) -> list[tuple[str, Any | None]]:
    """Return ``(name, graphic_or_none)`` pairs for the current selection.

    Writer images are looked up by name because Writer insert resolves and
    presence-checks by name (``insert_vision_result_into_writer``); in other
    documents a name may be empty or repeat on another sheet, so the shape is
    kept.
    """
    pairs = visual_helpers.graphic_objects_in_selection(doc)
    if not pairs:
        raise visual_helpers.no_image_selected_error(doc)
    if is_writer(doc):
        return [(name, None) for name, _unused in pairs]
    return pairs


def resolve_vision_image(ctx: Any, doc: Any, image_name: str, graphic: Any | None = None) -> tuple[Any, bytes]:
    """Return the graphic to OCR and its image bytes (format rules: ``docs/images/recognition.md`` §10 Error).

    Uses *graphic* when given, else looks up *image_name*, else reads the selected graphic.
    """
    graphic_obj = visual_helpers.find_image(doc, image_name, graphic)
    try:
        image_bytes = export_graphic_object_to_bytes(
            ctx,
            graphic_obj,
            visible_only=True,
            jpeg_fallback_max_bytes=VISION_IMAGE_MAX_BYTES,
        )
    except Exception as exc:
        reraise_if_disposed(exc)
        if image_name:
            message = _("Image '{name}' could not be exported: {error}").format(name=image_name, error=exc)
        else:
            message = _("Could not export the selected image: {error}").format(error=exc)
        raise ToolExecutionError(message, code="IMAGE_EXPORT_FAILED", details={"image_name": image_name}) from exc
    if not image_bytes:
        # A kept shape of a closed document exports as no data; this read raises DocumentDisposedError.
        uno_read(doc.getURL, "")
        if not image_name:
            raise visual_helpers.no_image_selected_error(doc)
        raise ToolExecutionError(
            _("Image '{name}' could not be exported.").format(name=image_name),
            code="IMAGE_NOT_FOUND",
            details={"image_name": image_name},
        )
    # Bake stores the scratch page as the file resolution, and a passthrough JPEG
    # keeps its JFIF density. 72 DPI keeps Docling's page in pixels of this export.
    return graphic_obj, neutral_ocr_image_bytes(image_bytes)


def _validate_helper(helper: str) -> str:
    name = helper.strip()
    if not name:
        raise ToolExecutionError("helper is required", code="VISION_ERROR")
    if name not in HELPER_NAMES:
        raise ToolExecutionError(f"Unknown helper {name!r}", code="VISION_ERROR")
    return name


# ISO 639-2 codes that mean no usable OCR language (LibreOffice sets "zxx" for Language → None).
_UNKNOWN_LOCALE_CODES = frozenset({"zxx", "und", "mul"})


def _format_uno_locale(locale: Any) -> str | None:
    """Format a UNO Locale as ``Language`` or ``Language-Country``, preserving region tags like ``zh-TW``."""
    if locale is None:
        return None
    language = locale.Language
    if not isinstance(language, str):
        return None
    language = language.strip()
    if not language:
        return None
    low = language.lower()
    if low in _UNKNOWN_LOCALE_CODES:
        return None
    # LibreOffice stores full BCP-47 tags with script subtags (e.g. zh-Hant-TW) in Variant under Language="qlt".
    if low == "qlt":
        variant = locale.Variant
        variant_str = variant.strip() if isinstance(variant, str) else ""
        return variant_str if variant_str and variant_str.lower() not in _UNKNOWN_LOCALE_CODES else None
    country = locale.Country
    country_str = country.strip() if isinstance(country, str) else ""
    return f"{language}-{country_str}" if country_str else language


def _locale_prop_for_text(text: str) -> str:
    """Choose the LibreOffice CharLocale* property matching the dominant script of *text*.

    LibreOffice keeps Western (CharLocale), Asian (CharLocaleAsian), and Complex
    (CharLocaleComplex) locales independently on every paragraph and cell; a CJK or
    CTL paragraph still carries the default Western CharLocale alongside its real script locale.
    Uses a local Unicode-range scan rather than ``com.sun.star.i18n.BreakIterator.getScriptType``
    to avoid creating a UNO service and making per-character bridge calls on the main thread;
    the ranges follow LibreOffice's ``i18nutil/source/utility/scriptclass.cxx`` ``scriptList``,
    with blocks absent from ``scriptList`` (Ethiopic Supplement, Samaritan, Mandaic) matching
    ``i18nutil/source/utility/unicode.cxx`` ``unicode::getScriptClassFromUScriptCode``.
    """
    western = asian = complex_cnt = 0
    for ch in text:
        if not ch.isalpha():
            continue
        cp = ord(ch)
        if (
            0x1100 <= cp <= 0x11FF
            or 0x3040 <= cp <= 0x318F
            or 0x3400 <= cp <= 0x4DBF
            or 0x4E00 <= cp <= 0x9FFF
            or 0xAC00 <= cp <= 0xD7AF
            or 0xF900 <= cp <= 0xFAFF
            or 0xFF00 <= cp <= 0xFFEF
            or 0x20000 <= cp <= 0x2FA1F
        ):
            asian += 1
        elif (
            0x0590 <= cp <= 0x0EFF
            or 0x0F00 <= cp <= 0x109F
            or 0x1200 <= cp <= 0x139F
            or 0x1780 <= cp <= 0x18AF
            or 0xFB1D <= cp <= 0xFDFF
            or 0xFE70 <= cp <= 0xFEFF
        ):
            complex_cnt += 1
        else:
            western += 1
    if asian > western and asian >= complex_cnt:
        return "CharLocaleAsian"
    if complex_cnt > western and complex_cnt > asian:
        return "CharLocaleComplex"
    return "CharLocale"


def _read_uno_locale(obj: Any, prop: str = "CharLocale") -> str | None:
    try:
        locale = obj.getPropertyValue(prop)
    except Exception as exc:
        reraise_if_disposed(exc)
        return None
    return _format_uno_locale(locale)


def _uno_text(obj: Any) -> str:
    raw = uno_read(lambda: obj.getString(), "")
    return raw.strip() if isinstance(raw, str) else ""


def _range_cursor_locale(cursor: Any) -> str | None:
    text = _uno_text(cursor)
    if not text:
        return None
    prop = _locale_prop_for_text(text)
    tag = _read_uno_locale(cursor, prop)
    if tag:
        return tag
    # A range spanning mixed CharLocale runs reads as void/None; collapsing reads the first run.
    cursor.collapseToStart()
    return _read_uno_locale(cursor, prop)


def _writer_nearby_locale(graphic_obj: Any) -> str | None:
    try:
        anchor = graphic_obj.getAnchor()
        if anchor is None:
            return None
        text_obj = anchor.getText()
        if text_obj is None:
            return None
    except Exception as exc:
        reraise_if_disposed(exc)
        return None

    for move in (None, "prev", "next"):
        try:
            cur = text_obj.createTextCursorByRange(anchor)
            if move == "prev":
                cur.gotoStartOfParagraph(False)
                if not cur.gotoPreviousParagraph(False):
                    continue
            elif move == "next":
                cur.gotoEndOfParagraph(False)
                if not cur.gotoNextParagraph(False):
                    continue
            else:
                cur.gotoStartOfParagraph(False)
            cur.gotoEndOfParagraph(True)
            tag = _range_cursor_locale(cur)
        except Exception as exc:
            reraise_if_disposed(exc)
            continue
        if tag:
            return tag
    return None


def _calc_nearby_locale(graphic_obj: Any) -> str | None:
    try:
        # Calc's Anchor is an XCell (cell-anchored) or XSpreadsheet (page-anchored;
        # sc/source/ui/unoobj/shapeuno.cxx ScShapeObj::getPropertyValue).
        anchor = graphic_obj.getPropertyValue("Anchor")
    except Exception as exc:
        reraise_if_disposed(exc)
        return None
    if anchor is None:
        return None
    # Empty cells (and sheets, which have no getString) fall through so a default Western
    # cell locale never shadows the UI locale on a CJK spreadsheet.
    text = _uno_text(anchor)
    if not text:
        return None
    return _read_uno_locale(anchor, _locale_prop_for_text(text))


def _draw_nearby_locale(graphic_obj: Any) -> str | None:
    # SvxShape::getParent() (svx/source/unodraw/unoshape.cxx:3667) returns the draw page or enclosing group.
    parent = uno_read(lambda: graphic_obj.getParent(), None)
    if parent is None:
        return None
    for idx in range(uno_read(lambda: int(parent.getCount()), 0)):
        shape = uno_read(lambda: parent.getByIndex(idx), None)
        if shape is None or shape == graphic_obj:
            continue
        text = _uno_text(shape)
        if not text:
            continue
        # Draw/Impress text locales live on the text cursor, not always the shape itself.
        try:
            cur = shape.createTextCursor()
            cur.gotoStart(False)
            cur.gotoEnd(True)
            tag = _range_cursor_locale(cur)
        except Exception as exc:
            reraise_if_disposed(exc)
            tag = _read_uno_locale(shape, _locale_prop_for_text(text))
        if tag:
            return tag
    return None


def _nearby_locale(doc: Any, graphic_obj: Any) -> str | None:
    if is_writer(doc):
        return _writer_nearby_locale(graphic_obj)
    if is_calc(doc):
        return _calc_nearby_locale(graphic_obj)
    if is_draw(doc):
        return _draw_nearby_locale(graphic_obj)
    return None


def _resolve_locale_candidates(ctx: Any, doc: Any, graphic_obj: Any) -> list[str]:
    """Ordered, deduplicated OCR language candidates: nearby text -> graphic -> UI locale -> ``en``.

    Keeps the region (e.g. ``zh-TW``) so Traditional Chinese reaches Docling and Paddle.
    """
    raw_candidates: list[str | None] = [
        _nearby_locale(doc, graphic_obj),
        _read_uno_locale(graphic_obj),
    ]
    lo_locale = get_lo_locale(ctx)
    if lo_locale:
        raw_candidates.append(lo_locale.replace("_", "-"))
    raw_candidates.append("en")

    candidates: list[str] = []
    seen: set[str] = set()
    for tag in raw_candidates:
        if not tag:
            continue
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            candidates.append(tag)
    return candidates


def run_trusted_vision(
    ctx: Any,
    doc: Any,
    *,
    helper: str,
    params: dict[str, Any] | None = None,
    cancel: SendCancellation | None = None,
    on_exported: Callable[[dict[str, Any], bytes], None] | None = None,
    graphic: Any | None = None,
) -> dict[str, Any]:
    """Export graphic bytes and run a trusted vision helper in the user venv.

    *cancel* aborts the venv OCR mid-run. Callers pass it explicitly: *ctx* is
    the UNO component context, which never carries the tool's stop flag.
    *on_exported*, if given, runs on the calling thread after the export and
    size check with the exact params dict the OCR call sends and the image bytes.
    *graphic* is the shape discovery found for a non-Writer image.
    """
    name = _validate_helper(helper)
    params_dict = merge_vision_params(params)

    def _export_on_main_thread() -> tuple[bytes, dict[str, Any], list[str], dict[str, Any]]:
        # Graphic lookup, image export, and locale are UNO. OCR itself is not.
        image_name = str(params_dict.get("image_name") or "")
        graphic_obj, image_bytes = resolve_vision_image(ctx, doc, image_name, graphic)
        # Always inferred on the host so stale config or caller params.lang cannot override it.
        lang_candidates = _resolve_locale_candidates(ctx, doc, graphic_obj)
        context: dict[str, Any] = {"source": "graphic_name", "image_name": image_name} if image_name else {"source": "selection"}
        return image_bytes, params_dict, lang_candidates, context

    try:
        image_bytes, params_out, lang_candidates, context = main.call(_export_on_main_thread)
    except Exception as exc:
        # list_graphic_objects raises LibreOffice's own DisposedException for a closed Writer
        # document (sw/source/uibase/uno/unotxdoc.cxx:SwXTextDocument::ThrowIfInvalid).
        reraise_if_disposed(exc)
        raise
    if len(image_bytes) > VISION_IMAGE_MAX_BYTES:
        raise ToolExecutionError(
            _("Image is too large to send to the vision worker ({size} bytes; limit {limit}).").format(
                size=len(image_bytes), limit=VISION_IMAGE_MAX_BYTES
            ),
            code="IMAGE_TOO_LARGE",
            details={"size": len(image_bytes), "limit": VISION_IMAGE_MAX_BYTES},
        )
    base_params = {k: v for k, v in params_out.items() if k != "image_name"}
    dropped_langs: list[str] = []
    used_lang = lang_candidates[0]
    result: dict[str, Any] = {}
    for lang in lang_candidates:
        used_lang = lang
        spec_params = {**base_params, "lang": lang}
        spec: dict[str, Any] = {"helper": name, "params": spec_params}
        if on_exported is not None:
            on_exported(spec["params"], image_bytes)
        # venv OCR (can take minutes; client._resolve_vision_timeout_sec sets the limit) stays on this thread.
        result = run_vision(ctx, spec, image_bytes, context=context, cancel=cancel)
        if result.get("status") != "error" or result.get("code") != "OCR_LANGUAGE_UNSUPPORTED":
            break
        if is_cancelled(cancel):
            break
        dropped_langs.append(lang)
    if dropped_langs and result.get("status") == "ok":
        result = dict(result)
        note = _("OCR engine does not support {unsupported}; used {used} instead.").format(
            unsupported=", ".join(dropped_langs),
            used=used_lang,
        )
        existing_warnings = result.get("warnings")
        warnings = list(existing_warnings) if isinstance(existing_warnings, list) else []
        warnings.append(note)
        result["warnings"] = warnings
        existing_msg = str(result.get("message") or "").strip()
        result["message"] = f"{existing_msg} {note}" if existing_msg else note
    return result


def result_notes(results: list[dict[str, Any]]) -> str:
    """Distinct non-empty per-image ``message`` values (the OCR language-fallback note), space-joined."""
    notes = dict.fromkeys(
        note.strip() for r in results if isinstance(note := r.get("message"), str) and note.strip()
    )
    return " ".join(notes)


@dataclass
class VisionBatch:
    """Accumulates and formats batch multi-image OCR results."""

    helper: str
    target_names: list[str] = field(default_factory=list)
    insert_into_document: bool = True
    results: list[dict[str, Any]] = field(default_factory=list)
    failures: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    deleted_images: list[str] = field(default_factory=list)
    kept_images: list[str] = field(default_factory=list)
    inserted_count: int = 0
    recorded: bool = False
    stopped_early: bool = False
    cancelled: bool = False

    def _source_image_fields(self) -> dict[str, Any]:
        """Names of images removed after insert, and of images kept because the delete cannot be tracked."""
        fields: dict[str, Any] = {}
        if self.deleted_images:
            fields["deleted_images"] = list(self.deleted_images)
        if self.kept_images:
            fields["kept_images_delete_not_trackable"] = list(self.kept_images)
        return fields

    def payload(self) -> dict[str, Any]:
        if self.cancelled:
            err_out = user_stopped_payload(_("Cancelled by user."))
            if self.results:
                err_out["images_processed"] = len(self.results)
                err_out["image_names"] = [str(r.get("image_name")) for r in self.results]
                err_out["inserted"] = self.inserted_count > 0
                err_out["partial"] = True
                err_out["individual_results"] = list(self.results)
                err_out.update(self._source_image_fields())
            if self.recorded:
                err_out["recorded"] = True
            return err_out

        if self.failures:
            first_name, first = self.failures[0]
            failed = dict(first)
            failed_names = [n for n, _unused in self.failures]
            failed["images_processed"] = len(self.results)
            failed["image_names"] = [str(r.get("image_name")) for r in self.results]
            failed["failed_image"] = first_name
            failed["failed_images"] = failed_names
            failed["inserted"] = self.inserted_count > 0
            failed["partial"] = bool(self.results)
            failed["individual_results"] = list(self.results)
            failed.update(self._source_image_fields())
            if self.recorded:
                failed["recorded"] = True
            if len(self.target_names) > 1:
                failed["message"] = _("OCR failed for {failed} ({error}); {count} of {total} images completed.").format(
                    failed=", ".join(failed_names),
                    error=str(first.get("message") or "error"),
                    count=len(self.results),
                    total=len(self.target_names),
                )
            return failed

        full_parts = [str(r.get("full_text") or "") for r in self.results]
        warnings: list[Any] = []
        for r in self.results:
            w = r.get("warnings")
            if isinstance(w, list):
                warnings.extend(w)
        metrics: dict[str, Any] = {"images_processed": len(self.results)}
        if len(self.results) == 1:
            single_metrics = self.results[0].get("metrics")
            if isinstance(single_metrics, dict):
                metrics.update(single_metrics)

        inserted = self.inserted_count > 0
        image_names = list(self.target_names)
        if self.stopped_early:
            image_names = list(self.target_names[: len(self.results)])
            message = _("Stopped after {count} of {total} images.").format(count=len(self.results), total=len(self.target_names))
        elif inserted:
            message = _("OCR complete ({count} images).").format(count=len(self.results)) if len(self.results) > 1 else _("OCR complete.")
        elif self.insert_into_document:
            message = _("OCR complete. No text detected.")
        else:
            message = _("OCR complete (text returned only; not inserted).")

        notes = result_notes(self.results)
        if notes:
            message = f"{message} {notes}"

        res_out: dict[str, Any] = {
            "status": "ok",
            "helper": self.helper,
            "full_text": "\n\n".join(part for part in full_parts if part),
            "html": self.results[-1].get("html") if len(self.results) == 1 else "",
            "metrics": metrics,
            "warnings": warnings,
            "inserted": inserted,
            "images_processed": len(self.results),
            "image_names": image_names,
            "image_name": image_names[0] if image_names else None,
            "message": message,
            "individual_results": list(self.results),
        }
        if self.stopped_early:
            res_out["stopped"] = True
            res_out["partial"] = True
        if self.recorded:
            res_out["recorded"] = True
        res_out.update(self._source_image_fields())
        return res_out


def run_and_insert_vision_for_selection(
    ctx: Any,
    doc: Any,
    *,
    helper: str,
    params: dict[str, Any] | None = None,
    insert_into_document: bool = True,
    cancel: SendCancellation | None = None,
    on_exported: Callable[[dict[str, Any], bytes], None] | None = None,
    on_discovered: Callable[[list[tuple[str, Any | None]]], None] | None = None,
) -> dict[str, Any]:
    """OCR each graphic in the selection (or one named image) and optionally insert.

    Discovers graphics while the selection is intact, then OCRs and inserts by
    ``image_name`` (or the kept discovered shape for a Calc/Draw/Impress
    image) so a text-range selection is collapsed before any edit and intervening
    text is never replaced.

    *on_discovered*, if given, runs on the calling thread with the discovered
    ``(name, graphic_or_none)`` list and must not touch UNO.
    UNO discovery and insert are marshaled to the main thread. The venv OCR call
    inside ``run_trusted_vision`` is not.
    """
    name = _validate_helper(helper)

    params_dict = dict(params) if params is not None else {}
    explicit_name = str(params_dict.get("image_name") or "").strip()

    def _discover() -> list[tuple[str, Any | None]]:
        if explicit_name:
            return [(explicit_name, None)]
        # Capture names (and shapes for non-Writer images) before any insert collapses/clears the selection.
        return discover_vision_images(doc)

    batch = VisionBatch(helper=name, insert_into_document=insert_into_document)
    try:
        discovered = main.call(_discover)
        batch.target_names = [img_name for img_name, _unused in discovered]
        if on_discovered is not None:
            on_discovered(discovered)

        def _insert_one(res: dict[str, Any], per_insert: dict[str, Any], graphic: Any | None) -> tuple[vision_egress.VisionInsertOutcome, bool]:
            return vision_egress.insert_vision_result(ctx, doc, res, params=per_insert, graphic=graphic)

        for idx, (image_name, graphic) in enumerate(discovered):
            if is_cancelled(cancel):
                if batch.results:
                    batch.stopped_early = True
                    break
                batch.cancelled = True
                return batch.payload()

            per_params = dict(params_dict)
            per_params["image_name"] = image_name
            outcome: vision_egress.VisionInsertOutcome | None = None
            recorded = False
            try:
                result = run_trusted_vision(ctx, doc, helper=name, params=per_params, cancel=cancel, on_exported=on_exported, graphic=graphic)
                if result.get("status") != "error" and insert_into_document:
                    outcome, recorded = main.call(lambda: _insert_one(result, per_params, graphic), bound_scope=None)
            except SendCancelled:
                raise
            except (CalcError, ToolExecutionError) as exc:
                failure = error_result(exc.code, str(exc), helper=name, details=exc.details)
                if "worker" in exc.details:
                    if is_cancelled(cancel):
                        if batch.results:
                            batch.stopped_early = True
                            break
                        batch.cancelled = True
                        return batch.payload()
                    if not batch.results:
                        raise
                    log.exception("Vision OCR worker failed for image %r", image_name)
                    # A worker-level failure (timeout, IPC/spawn error) stops the run because the
                    # next image would likely hit it too, while finished images are still reported.
                    batch.failures.append((image_name, failure))
                    break
                batch.failures.append((image_name, failure))
                continue
            except Exception as exc:
                reraise_if_disposed(exc)
                if not batch.results:
                    raise
                log.exception("Vision OCR failed for image %r", image_name)
                # An unexpected exception stops the run because the next image would likely hit it too,
                # while finished images are still reported.
                batch.failures.append((image_name, error_result("VISION_ERROR", str(exc), helper=name)))
                break

            if result.get("status") == "error":
                if result.get("code") == "USER_STOPPED":
                    if not batch.results:
                        return result
                    batch.stopped_early = True
                    break
                batch.failures.append((image_name, result))
                continue

            if insert_into_document and outcome is not None:
                if outcome != "empty":
                    batch.inserted_count += 1
                    batch.recorded = batch.recorded or recorded
                if outcome == "image_deleted":
                    batch.deleted_images.append(image_name)
                elif outcome == "image_kept":
                    batch.kept_images.append(image_name)
            result["image_name"] = image_name
            result["discovered_index"] = idx
            if not isinstance(result.get("context"), dict):
                result["context"] = {"image_name": image_name}
            else:
                result["context"]["image_name"] = image_name
            batch.results.append(result)

        return batch.payload()
    except SendCancelled:
        batch.cancelled = True
        return batch.payload()
