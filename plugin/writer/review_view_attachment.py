# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""One registry for Writer review UI hooks per open document (toolbar, context menu, click popup)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

import uno
from com.sun.star.awt import Point
from plugin.doc.document_helpers import UNKNOWN_DOC_KEY, compute_doc_key
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE
from plugin.framework.errors import is_disposal
from plugin.framework.queue_executor import main
from plugin.framework.scratch_writer import is_scratch_document, run_after_scratch_loads
from plugin.framework.uno_context import get_desktop, get_runtime_uid, uno_same
from plugin.framework.uno_listeners import BaseModifyListener, controller_alive, install_view_doc_listener
from plugin.writer import change_context_menu, review_click_popup
from plugin.writer.review_scan import agent_change_presence

log = logging.getLogger(__name__)

TOOLBAR_RESOURCE_URL = "private:resource/toolbar/addon_org.extension.writeragent.toolbar"

_DOCK_NEW_ROW_Y = 30000

_lock = threading.RLock()
_doc_listener: Any = None
_pending_refresh: set[str] = set()
_pending_lock = threading.Lock()


def attachment_key(model: Any) -> str:
    """Stable per-document key (RuntimeUID / URL), else ``id:<object id>``."""
    key = compute_doc_key(model)
    if key != UNKNOWN_DOC_KEY:
        return key
    return "id:%d" % id(model)


def is_writer(model: Any) -> bool:
    """Writer check for the registry.

    Unlike ``plugin.framework.doc_type.is_writer``, it re-raises the raw UNO
    disposal exception (like ``register_controller``'s arm) and does not assert
    the main thread.
    """
    try:
        return bool(model is not None and model.supportsService(TEXT_DOCUMENT_SERVICE))
    except Exception as exc:
        if is_disposal(exc):
            raise
        return False


def layout_manager(model: Any) -> Any | None:
    try:
        controller = model.getCurrentController()
        if controller is None:
            return None
        frame = controller.getFrame()
        if frame is None:
            return None
        return frame.LayoutManager
    except Exception:
        log.debug("review_view_attachment: layout manager lookup failed", exc_info=True)
        return None


@dataclass
class ReviewViewAttachment:
    """Per-document review hooks: modify listener, toolbar dock state, per-view controllers."""

    key: str
    model: Any
    modify_listener: Any | None = None
    toolbar_docked: bool = False
    controllers: list[tuple[Any, Any, Any]] = field(default_factory=list)  # ctrl, interceptor, click handler


_attachments: dict[str, ReviewViewAttachment] = {}


class ReviewModifyListener(BaseModifyListener):
    """Toolbar visibility recount when native UI resolves agent changes."""

    _key: str

    def __init__(self, key: str) -> None:
        super().__init__()
        self._key = key

    def on_modified(self, aEvent: Any) -> None:  # noqa: N803 -- UNO signature
        # Every keystroke fires this, so it only queues one deferred recount per main-loop
        # turn; ``_run_deferred_refresh`` does the LayoutManager lookup and skips the recount
        # while the toolbar is hidden.
        schedule_toolbar_refresh(aEvent.Source, self._key)

    def disposing(self, Source: Any) -> None:  # noqa: N802, N803 -- UNO signature
        with _lock:
            attachment = _attachments.get(self._key)
            if attachment is None or attachment.modify_listener is not self:
                return
            _attachments.pop(self._key, None)
        _clear_pending(self._key)
        _teardown_attachment(attachment, remove_modify_listener=False)


def _dock_top(lm: Any) -> bool:
    try:
        area = uno.Enum("com.sun.star.ui.DockingArea", "DOCKINGAREA_TOP")
        pos = Point()
        pos.X = 0
        pos.Y = _DOCK_NEW_ROW_Y
        lm.dockWindow(TOOLBAR_RESOURCE_URL, area, pos)
        return True
    except Exception:
        log.debug("review_view_attachment: dock-to-top failed", exc_info=True)
        return False


def refresh_review_toolbar(model: Any) -> None:
    """Show the review fast-travel toolbar only while the document has pending agent changes.

    The toolbar is declared statically in Addons.xcu and named/hidden-by-default in
    WriterWindowState.xcu. Visibility follows ``agent_change_presence(model, stop_at_first=True)``.
    LayoutManager calls must run on the UNO main thread (main.call, action handlers, modify events).
    """
    if model is None:
        return
    try:
        lm = layout_manager(model)
        if lm is None:
            return
        count, reliable = agent_change_presence(model, stop_at_first=True)
        if not reliable:
            return
        if count > 0:
            lm.showElement(TOOLBAR_RESOURCE_URL)
            uid = get_runtime_uid(model) or None
            key = attachment_key(model)
            with _lock:
                attachment = _attachments.get(key)
                docked = attachment.toolbar_docked if attachment is not None else False
            if uid is None or not docked:
                if _dock_top(lm):
                    mark_toolbar_docked(model)
        else:
            lm.hideElement(TOOLBAR_RESOURCE_URL)
    except Exception:
        log.debug("review_view_attachment: refresh failed", exc_info=True)


def schedule_toolbar_refresh(model: Any, key: str) -> None:
    """Queue one toolbar recount on a later main-thread turn."""
    with _pending_lock:
        if key in _pending_refresh:
            return
        _pending_refresh.add(key)

    try:
        main.post(_run_deferred_refresh, model, key)
    except Exception:
        with _pending_lock:
            _pending_refresh.discard(key)
        log.debug("review_view_attachment: could not queue toolbar recount", exc_info=True)


def _run_deferred_refresh(model: Any, key: str) -> None:
    with _pending_lock:
        if key not in _pending_refresh:
            return
        _pending_refresh.discard(key)
    try:
        lm = layout_manager(model)
        if lm is not None and lm.isElementVisible(TOOLBAR_RESOURCE_URL):
            refresh_review_toolbar(model)
    except Exception:
        log.debug("review_view_attachment: deferred refresh failed", exc_info=True)


def _clear_pending(key: str) -> None:
    with _lock:
        attachment = _attachments.get(key)
        if attachment is not None:
            attachment.toolbar_docked = False
    with _pending_lock:
        _pending_refresh.discard(key)


def _get_or_create(model: Any) -> ReviewViewAttachment:
    key = attachment_key(model)
    with _lock:
        attachment = _attachments.get(key)
        if attachment is None:
            attachment = ReviewViewAttachment(key=key, model=model)
            _attachments[key] = attachment
        else:
            attachment.model = model
        return attachment


def ensure_modify_listener(model: Any) -> None:
    """Attach one modify listener per document (idempotent)."""
    attachment = _get_or_create(model)
    with _lock:
        if attachment.modify_listener is not None:
            return
        listener = ReviewModifyListener(attachment.key)
    try:
        model.addModifyListener(listener)
    except Exception:
        log.debug("review_view_attachment: modify listener registration failed", exc_info=True)
        return
    with _lock:
        attachment.modify_listener = listener


def _release_controller(controller: Any, interceptor: Any, click_handler: Any) -> None:
    try:
        controller.releaseContextMenuInterceptor(interceptor)
    except Exception:
        log.debug("review_view_attachment: releaseContextMenuInterceptor failed", exc_info=True)
    # removeMouseClickHandler touches a disposed view listener list; skip when already dead.
    try:
        if controller_alive(controller):
            controller.removeMouseClickHandler(click_handler)
    except Exception:
        log.debug("review_view_attachment: removeMouseClickHandler failed", exc_info=True)


def _teardown_attachment(attachment: ReviewViewAttachment, *, remove_modify_listener: bool) -> None:
    if remove_modify_listener and attachment.modify_listener is not None:
        try:
            attachment.model.removeModifyListener(attachment.modify_listener)
        except Exception:
            log.debug("review_view_attachment: modify listener removal failed", exc_info=True)
    for controller, interceptor, click_handler in list(attachment.controllers):
        _release_controller(controller, interceptor, click_handler)
    attachment.controllers.clear()


def release_document(model: Any) -> None:
    """Tear down all review hooks for one document (OnUnload / dispose)."""
    if model is None:
        return
    key = attachment_key(model)
    attachment: ReviewViewAttachment | None = None
    matched_key = key
    with _lock:
        candidate = _attachments.get(key)
        if candidate is not None:
            if uno_same(candidate.model, model):
                attachment = _attachments.pop(key, None)
        else:
            # Disposed models lose RuntimeUID/URL so attachment_key falls back to id(model);
            # scan by UNO identity so OnUnload on an already-disposed model still cleans up.
            for att_key, att in _attachments.items():
                if uno_same(att.model, model):
                    matched_key = att_key
                    attachment = _attachments.pop(att_key, None)
                    break
    _clear_pending(matched_key)
    if attachment is not None:
        _teardown_attachment(attachment, remove_modify_listener=True)


def register_controller(controller: Any) -> None:
    """Attach context-menu interceptor and click-review handler on one Writer view."""
    if controller is None:
        return
    cleanup_disposed_controllers()
    try:
        model = controller.getModel()
        if not is_writer(model) or is_scratch_document(model):
            return
        attachment = _get_or_create(model)
        with _lock:
            if any(uno_same(controller, ctrl) for ctrl, _i, _h in attachment.controllers):
                return
        interceptor = change_context_menu.make_interceptor(model)
        # detach_click_handler breaks the import cycle: disposing must not import this registry.
        click_handler = review_click_popup.ClickReviewHandler(model, detach_click_handler)
        # Every Writer view controller derives from SfxBaseController, which implements both interfaces.
        controller.registerContextMenuInterceptor(interceptor)
        controller.addMouseClickHandler(click_handler)
        with _lock:
            attachment.controllers.append((controller, interceptor, click_handler))
        ensure_modify_listener(model)
        refresh_review_toolbar(model)
        log.debug("review_view_attachment: registered on Writer controller")
    except Exception as exc:
        if is_disposal(exc):
            raise
        log.warning("review_view_attachment: register failed", exc_info=True)


def unregister_controllers_for_model(model: Any) -> None:
    """Drop controller hooks whose interceptor model matches *model* (one window closed)."""
    if model is None:
        return
    key = attachment_key(model)
    with _lock:
        attachment = _attachments.get(key)
        if attachment is None:
            return
        keep: list[tuple[Any, Any, Any]] = []
        removed: list[tuple[Any, Any, Any]] = []
        for triple in attachment.controllers:
            interceptor = triple[1]
            if uno_same(interceptor.model, model):
                removed.append(triple)
            else:
                keep.append(triple)
        attachment.controllers[:] = keep
    for controller, interceptor, click_handler in removed:
        _release_controller(controller, interceptor, click_handler)


def cleanup_disposed_controllers() -> None:
    """Remove disposed controllers from every attachment."""
    with _lock:
        for attachment in _attachments.values():
            alive: list[tuple[Any, Any, Any]] = []
            for ctrl, interceptor, handler in attachment.controllers:
                if controller_alive(ctrl):
                    alive.append((ctrl, interceptor, handler))
            attachment.controllers[:] = alive


def detach_click_handler(handler: Any) -> Any | None:
    """Remove *handler* from whichever attachment holds it; return its controller or None."""
    with _lock:
        for attachment in _attachments.values():
            for idx, (c, _i, h) in enumerate(attachment.controllers):
                if h is handler:
                    attachment.controllers.pop(idx)
                    return c
    return None


def mark_toolbar_docked(model: Any) -> None:
    attachment = _get_or_create(model)
    with _lock:
        attachment.toolbar_docked = True


def _on_document_unload(model: Any) -> None:
    release_document(model)


def _sweep_open_frames(ctx: Any) -> None:
    desktop = get_desktop(ctx)
    if desktop is None:
        return
    frames = desktop.getFrames()
    if frames is not None:
        for i in range(frames.getCount()):
            try:
                frame = frames.getByIndex(i)
                controller = frame.getController() if frame is not None else None
                model = controller.getModel() if controller is not None else None
                if is_writer(model):
                    register_controller(controller)
            except Exception:
                log.debug("review_view_attachment: frame %s skipped", i, exc_info=True)
    try:
        current = desktop.getCurrentFrame()
        if current is not None:
            controller = current.getController()
            model = controller.getModel() if controller is not None else None
            if is_writer(model):
                register_controller(controller)
    except Exception:
        log.debug("review_view_attachment: current frame skipped", exc_info=True)


def _register_after_scratch_loads(controller: Any) -> None:
    """Defer controller registration until any in-flight scratch load registers its RuntimeUID.

    ``OnViewCreated`` arrives inside the load, before the scratch id is registered.
    """
    run_after_scratch_loads(lambda: register_controller(controller))


def install(ctx: Any) -> None:
    """Register review hooks on open Writer views and on views opened later."""
    global _doc_listener
    try:
        _sweep_open_frames(ctx)
    except Exception:
        log.warning("review_view_attachment: initial sweep failed", exc_info=True)
    with _lock:
        if _doc_listener is not None:
            return
    listener = install_view_doc_listener(
        ctx,
        _register_after_scratch_loads,
        "review_view_attachment",
        on_unload=_on_document_unload,
    )
    if listener is not None:
        with _lock:
            _doc_listener = listener


def reset_for_tests() -> None:
    """Clear tracked view attachments and the global view listener (tests only)."""
    global _doc_listener
    with _lock:
        _attachments.clear()
        _doc_listener = None
    with _pending_lock:
        _pending_refresh.clear()
