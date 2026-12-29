# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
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
"""Unified and exception-safe base classes for UNO listeners to reduce boilerplate.

These base classes provide empty default implementations for standard event callbacks
and apply try/except logging blocks around execution to prevent Python exceptions from
leaking into PyUNO and causing LibreOffice to crash or segfault.

``ListenerBoundary`` is the one signal a generic ``except Exception`` must not
swallow. The listener base classifies the main-thread guard and real disposal
into that type, and re-raises a close or termination veto as the original UNO
exception. An ordinary runtime error stays a logged failure.
"""

from __future__ import annotations

import functools
import logging
from typing import Any, Callable, NoReturn, TYPE_CHECKING

from plugin.framework.errors import is_disposal
from plugin.framework.thread_guard import THREAD_VIOLATION_MARK

log = logging.getLogger(__name__)

# Safe imports for optional PyUNO environment (ensures unit test compatibility outside of LO)
HAVE_UNO = False

if TYPE_CHECKING:
    uno: Any

    class _BaseParent:
        pass

    class _XEventListenerParent:
        pass

    class _XActionListenerParent:
        pass

    class _XItemListenerParent:
        pass

    class _XTextListenerParent:
        pass

    class _XKeyListenerParent:
        pass

    class _XWindowListenerParent:
        pass

    class _XAdjustmentListenerParent:
        pass

    class _XDocumentEventListenerParent:
        pass

    class _XActivationEventListenerParent:
        pass

    class _XContainerListenerParent:
        pass

    class _XMouseListenerParent:
        pass

    class _XFocusListenerParent:
        pass

    class _XMouseClickHandlerParent:
        pass

    class _XKeyHandlerParent:
        pass

    class _XTopWindowListenerParent:
        pass

    class _XModifyListenerParent:
        pass

    class _XCloseListenerParent:
        pass

    class _XTerminateListenerParent:
        pass

    class _XStatusListenerParent:
        pass
else:
    # Each fallback is its own class. One shared stub is a duplicate base
    # on BaseListener(_BaseParent, _XEventListenerParent).
    try:
        import uno
        import unohelper
        from com.sun.star.lang import XEventListener as _XEventListenerParent
        from com.sun.star.awt import (
            XActionListener as _XActionListenerParent,
            XAdjustmentListener as _XAdjustmentListenerParent,
            XItemListener as _XItemListenerParent,
            XTextListener as _XTextListenerParent,
            XKeyListener as _XKeyListenerParent,
            XKeyHandler as _XKeyHandlerParent,
            XWindowListener as _XWindowListenerParent,
            XMouseListener as _XMouseListenerParent,
            XFocusListener as _XFocusListenerParent,
            XMouseClickHandler as _XMouseClickHandlerParent,
            XTopWindowListener as _XTopWindowListenerParent,
        )
        from com.sun.star.document import XDocumentEventListener as _XDocumentEventListenerParent
        from com.sun.star.sheet import XActivationEventListener as _XActivationEventListenerParent
        from com.sun.star.container import XContainerListener as _XContainerListenerParent
        from com.sun.star.util import (
            XCloseListener as _XCloseListenerParent,
            XModifyListener as _XModifyListenerParent,
        )
        from com.sun.star.frame import XTerminateListener as _XTerminateListenerParent
        from com.sun.star.frame import XStatusListener as _XStatusListenerParent

        _BaseParent = unohelper.Base
        HAVE_UNO = True
    except ImportError:
        _BaseParent = type("_DummyBase", (), {})
        _XEventListenerParent = type("_DummyEventListener", (), {})
        _XActionListenerParent = type("_DummyActionListener", (), {})
        _XItemListenerParent = type("_DummyItemListener", (), {})
        _XTextListenerParent = type("_DummyTextListener", (), {})
        _XKeyListenerParent = type("_DummyKeyListener", (), {})
        _XKeyHandlerParent = type("_DummyKeyHandler", (), {})
        _XWindowListenerParent = type("_DummyWindowListener", (), {})
        _XAdjustmentListenerParent = type("_DummyAdjustmentListener", (), {})
        _XDocumentEventListenerParent = type("_DummyDocumentEventListener", (), {})
        _XActivationEventListenerParent = type("_DummyActivationListener", (), {})
        _XContainerListenerParent = type("_DummyContainerListener", (), {})
        _XMouseListenerParent = type("_DummyMouseListener", (), {})
        _XFocusListenerParent = type("_DummyFocusListener", (), {})
        _XMouseClickHandlerParent = type("_DummyMouseClickHandler", (), {})
        _XTopWindowListenerParent = type("_DummyTopWindowListener", (), {})
        _XModifyListenerParent = type("_DummyModifyListener", (), {})
        _XCloseListenerParent = type("_DummyCloseListener", (), {})
        _XTerminateListenerParent = type("_DummyTerminateListener", (), {})
        _XStatusListenerParent = type("_DummyStatusListener", (), {})


# Marker on wrappers from ``_catch_and_log``. Prefer this over ``id()`` so a
# collected wrapper cannot suppress wrapping a later override.
_CATCH_LOGGED_ATTR = "_writeragent_catch_and_log"


class ListenerBoundary(BaseException):
    """Signal that must leave a UNO listener. ``except Exception`` cannot catch it.

    The listener base is the only classifier. Call sites do not keep a second
    list of CloseVeto / TerminationVeto / DisposedException / thread-guard
    names. ``kind`` keeps those cases from being mistaken for each other:

    - ``thread``: main-thread guard. Not an empty document and not disposal.
    - ``disposed``: the desktop or document is gone. Not an empty document.
    - ``veto``: close or app-quit veto. The original UNO exception is what
      the bridge must see; this wrapper only carries it across the classifier.

    A bare ``RuntimeException`` / ``RuntimeError`` is none of these. It stays
    a logged callback failure, not disposal and not "nothing is open".
    """

    kind: str
    original: BaseException

    def __init__(self, kind: str, original: BaseException) -> None:
        self.kind = kind
        self.original = original
        super().__init__(str(original))


def listener_boundary(exc: BaseException) -> ListenerBoundary | None:
    """The one boundary for *exc*, or None when the callback may fail soft.

    None is an ordinary Python or UNO runtime error. Real disposal uses
    :func:`plugin.framework.errors.is_disposal`, so a ``RuntimeException``
    name is not disposal.
    """
    if isinstance(exc, ListenerBoundary):
        return exc
    if isinstance(exc, RuntimeError) and THREAD_VIOLATION_MARK in str(exc):
        return ListenerBoundary("thread", exc)
    name = type(exc).__name__
    if "CloseVetoException" in name or "TerminationVetoException" in name:
        return ListenerBoundary("veto", exc)
    if is_disposal(exc):
        return ListenerBoundary("disposed", exc)
    return None


def reraise_listener_boundary(exc: BaseException) -> NoReturn:
    """Re-raise *exc* so a generic ``except Exception`` cannot hide the boundary.

    A runtime error is re-raised as itself: not disposal, and not dropped as
    an empty document. A close or termination veto is re-raised as the
    original UNO exception so LibreOffice can still veto. The main-thread
    guard and real disposal leave as :class:`ListenerBoundary`.
    """
    if isinstance(exc, ListenerBoundary):
        if exc.kind == "veto":
            raise exc.original
        raise exc
    boundary = listener_boundary(exc)
    if boundary is None or boundary.kind == "veto":
        raise exc
    raise boundary from exc


def _catch_and_log(func: Any = None, *, failure: Any = None) -> Any:
    """Catch and log exceptions in UNO listener callbacks.

    ``failure`` is what a soft failure returns. ``sal_Bool`` methods pass
    ``failure=False``; the bridge type-errors on None.
    """

    def decorate(fn: Any) -> Any:
        @functools.wraps(fn)
        def wrapper(self: Any, ev: Any = None, *args: Any, **kwargs: Any) -> Any:
            try:
                return fn(self, ev, *args, **kwargs)
            except ListenerBoundary as boundary:
                # Already classified. A veto still has to be the UNO type.
                reraise_listener_boundary(boundary)
            except Exception as exc:
                # Classify before any per-type handler. A TypeError or ValueError
                # clause above this would treat a disposal or veto that subclasses
                # that type as a soft failure (None / False). disposing() must not
                # raise on real disposal: a throw stops the broadcaster from
                # notifying the remaining listeners. A veto is re-raised as the
                # original UNO exception. Any other runtime error is logged under
                # its type name and returns the failure value.
                signal = listener_boundary(exc)
                if signal is not None and signal.kind == "disposed" and fn.__name__ == "disposing":
                    log.debug("%s disposing: source already disposed", self.__class__.__name__)
                    return failure
                if signal is not None:
                    reraise_listener_boundary(exc)
                log.exception("%s failed in %s", self.__class__.__name__, fn.__name__)
                return failure

        setattr(wrapper, _CATCH_LOGGED_ATTR, (failure,))
        return wrapper

    if func is None:
        return decorate
    return decorate(func)


# ---------------------------------------------------------
# Static Base Classes
# ---------------------------------------------------------


class BaseListener(_BaseParent, _XEventListenerParent):
    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Discover callback names dynamically from base classes on the MRO with _CATCH_LOGGED_ATTR.
        for name, method in list(cls.__dict__.items()):
            if method is None or getattr(method, _CATCH_LOGGED_ATTR, None) is not None:
                continue
            base_method = None
            for base in cls.__mro__[1:]:
                candidate = base.__dict__.get(name)
                if candidate is not None and getattr(candidate, _CATCH_LOGGED_ATTR, None) is not None:
                    base_method = candidate
                    break
            if base_method is None:
                continue
            failure = getattr(base_method, _CATCH_LOGGED_ATTR)[0]
            setattr(cls, name, _catch_and_log(method, failure=failure))

    @_catch_and_log
    def disposing(self, Source: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_disposing(Source)

    def on_disposing(self, Source: Any) -> None:
        pass


class BaseContainerListener(BaseListener, _XContainerListenerParent):
    @_catch_and_log
    def elementInserted(self, Event: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_element_inserted(Event)

    @_catch_and_log
    def elementRemoved(self, Event: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_element_removed(Event)

    @_catch_and_log
    def elementReplaced(self, Event: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_element_replaced(Event)

    def on_element_inserted(self, Event: Any) -> None:
        pass

    def on_element_removed(self, Event: Any) -> None:
        pass

    def on_element_replaced(self, Event: Any) -> None:
        pass


class BaseActionListener(BaseListener, _XActionListenerParent):
    @_catch_and_log
    def actionPerformed(self, rEvent: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_action_performed(rEvent)

    def on_action_performed(self, rEvent: Any) -> None:
        pass


class BaseItemListener(BaseListener, _XItemListenerParent):
    @_catch_and_log
    def itemStateChanged(self, rEvent: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_item_state_changed(rEvent)

    def on_item_state_changed(self, rEvent: Any) -> None:
        pass


class CallbackListener(BaseActionListener, BaseItemListener):
    """Call a zero-argument function on a button click or a list/checkbox change.

    The event is not passed on. Failures go through the base classes' ``_catch_and_log``,
    so disposal and veto boundaries still reach the bridge.
    """

    _fn: Callable[[], Any]

    def __init__(self, fn: Callable[[], Any]) -> None:
        super().__init__()
        self._fn = fn

    def on_action_performed(self, rEvent: Any) -> None:
        self._fn()

    def on_item_state_changed(self, rEvent: Any) -> None:
        self._fn()


class BaseTextListener(BaseListener, _XTextListenerParent):
    @_catch_and_log
    def textChanged(self, rEvent: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_text_changed(rEvent)

    def on_text_changed(self, rEvent: Any) -> None:
        pass


class BaseKeyListener(BaseListener, _XKeyListenerParent):
    @_catch_and_log
    def keyPressed(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_key_pressed(e)

    @_catch_and_log
    def keyReleased(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_key_released(e)

    def on_key_pressed(self, e: Any) -> None:
        pass

    def on_key_released(self, e: Any) -> None:
        pass


class BaseWindowListener(BaseListener, _XWindowListenerParent):
    @_catch_and_log
    def windowResized(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_resized(e)

    @_catch_and_log
    def windowMoved(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_moved(e)

    @_catch_and_log
    def windowShown(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_shown(e)

    @_catch_and_log
    def windowHidden(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_hidden(e)

    def on_window_resized(self, rEvent: Any) -> None:
        pass

    def on_window_moved(self, rEvent: Any) -> None:
        pass

    def on_window_shown(self, rEvent: Any) -> None:
        pass

    def on_window_hidden(self, rEvent: Any) -> None:
        pass


class BaseAdjustmentListener(BaseListener, _XAdjustmentListenerParent):
    @_catch_and_log
    def adjustmentValueChanged(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_adjustment_value_changed(e)

    def on_adjustment_value_changed(self, e: Any) -> None:
        pass


class BaseTopWindowListener(BaseListener, _XTopWindowListenerParent):
    @_catch_and_log
    def windowOpened(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_opened(e)

    @_catch_and_log
    def windowClosing(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_closing(e)

    @_catch_and_log
    def windowClosed(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_closed(e)

    @_catch_and_log
    def windowMinimized(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_minimized(e)

    @_catch_and_log
    def windowNormalized(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_normalized(e)

    @_catch_and_log
    def windowActivated(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_activated(e)

    @_catch_and_log
    def windowDeactivated(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_window_deactivated(e)

    def on_window_opened(self, rEvent: Any) -> None:
        pass

    def on_window_closing(self, rEvent: Any) -> None:
        pass

    def on_window_closed(self, rEvent: Any) -> None:
        pass

    def on_window_minimized(self, rEvent: Any) -> None:
        pass

    def on_window_normalized(self, rEvent: Any) -> None:
        pass

    def on_window_activated(self, rEvent: Any) -> None:
        pass

    def on_window_deactivated(self, rEvent: Any) -> None:
        pass


class BaseDocumentEventListener(BaseListener, _XDocumentEventListenerParent):
    @_catch_and_log
    def documentEventOccured(self, Event: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_document_event(Event)

    def on_document_event(self, Event: Any) -> None:
        pass


class BaseActivationEventListener(BaseListener, _XActivationEventListenerParent):
    """Base listener for Calc sheet activation events (XActivationEventListener).

    Override on_active_spreadsheet_changed to react when the user switches sheets.
    The frame controller's addActivationEventListener / removeActivationEventListener
    methods accept instances of this class.
    """

    @_catch_and_log
    def activeSpreadsheetChanged(self, aEvent: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_active_spreadsheet_changed(aEvent)

    def on_active_spreadsheet_changed(self, aEvent: Any) -> None:
        pass


class BaseMouseListener(BaseListener, _XMouseListenerParent):
    @_catch_and_log
    def mousePressed(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_mouse_pressed(e)

    @_catch_and_log
    def mouseReleased(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_mouse_released(e)

    @_catch_and_log
    def mouseEntered(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_mouse_entered(e)

    @_catch_and_log
    def mouseExited(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_mouse_exited(e)

    def on_mouse_pressed(self, e: Any) -> None:
        pass

    def on_mouse_released(self, e: Any) -> None:
        pass

    def on_mouse_entered(self, e: Any) -> None:
        pass

    def on_mouse_exited(self, e: Any) -> None:
        pass


class BaseFocusListener(BaseListener, _XFocusListenerParent):
    @_catch_and_log
    def focusGained(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_focus_gained(e)

    @_catch_and_log
    def focusLost(self, e: Any) -> None:  # noqa: N802 -- UNO signature
        self.on_focus_lost(e)

    def on_focus_gained(self, e: Any) -> None:
        pass

    def on_focus_lost(self, e: Any) -> None:
        pass


class BaseMouseClickHandler(BaseListener, _XMouseClickHandlerParent):
    @_catch_and_log(failure=False)
    def mousePressed(self, e: Any) -> bool:  # noqa: N802 -- UNO signature
        return bool(self.on_mouse_pressed(e))

    @_catch_and_log(failure=False)
    def mouseReleased(self, e: Any) -> bool:  # noqa: N802 -- UNO signature
        return bool(self.on_mouse_released(e))

    def on_mouse_pressed(self, e: Any) -> bool:
        return False

    def on_mouse_released(self, e: Any) -> bool:
        return False


class BaseKeyHandler(BaseListener, _XKeyHandlerParent):
    @_catch_and_log(failure=False)
    def keyPressed(self, e: Any) -> bool:  # noqa: N802 -- UNO signature
        return bool(self.on_key_pressed(e))

    @_catch_and_log(failure=False)
    def keyReleased(self, e: Any) -> bool:  # noqa: N802 -- UNO signature
        return bool(self.on_key_released(e))

    def on_key_pressed(self, e: Any) -> bool:
        return False

    def on_key_released(self, e: Any) -> bool:
        return False


class BaseModifyListener(BaseListener, _XModifyListenerParent):
    """Base listener for model/sheet/controller change notifications (XModifyListener).

    Subclasses can either override ``on_modified(aEvent)`` or ``modified(aEvent)``.
    Any unhandled exception is caught and logged via ``_catch_and_log``.
    """

    @_catch_and_log
    def modified(self, aEvent: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_modified(aEvent)

    def on_modified(self, aEvent: Any) -> None:
        pass


class BaseCloseListener(BaseListener, _XCloseListenerParent):
    """Base listener for document close events (XCloseListener).

    Override ``on_query_closing`` (may raise CloseVetoException) and
    ``on_notify_closing`` to clean up resources synchronously before
    ``SfxBaseModel::dispose`` tears the document down.
    """

    @_catch_and_log
    def queryClosing(self, Source: Any, GetsOwnership: bool) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_query_closing(Source, GetsOwnership)

    @_catch_and_log
    def notifyClosing(self, Source: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_notify_closing(Source)

    def on_query_closing(self, Source: Any, GetsOwnership: bool) -> None:
        pass

    def on_notify_closing(self, Source: Any) -> None:
        pass


class BaseTerminateListener(BaseListener, _XTerminateListenerParent):
    """Base listener for desktop termination events (XTerminateListener).

    Override ``on_query_termination`` (or raise TerminationVetoException) and
    ``on_notify_termination`` to clean up resources before LibreOffice quits.
    """

    @_catch_and_log
    def queryTermination(self, Event: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_query_termination(Event)

    @_catch_and_log
    def notifyTermination(self, Event: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_notify_termination(Event)

    def on_query_termination(self, Event: Any) -> None:
        pass

    def on_notify_termination(self, Event: Any) -> None:
        pass


class BaseStatusListener(BaseListener, _XStatusListenerParent):
    """Base listener for dispatch feature state (XStatusListener)."""

    @_catch_and_log
    def statusChanged(self, Event: Any) -> None:  # noqa: N802, N803 -- UNO signature
        self.on_status_changed(Event)

    def on_status_changed(self, Event: Any) -> None:
        pass


class _StatusCapture(BaseStatusListener):
    """Holds the FeatureStateEvent from a synchronous addStatusListener call.

    Defined at module level so PyUNO's type table keeps one class, not one per query.
    """

    event: Any = None

    def on_status_changed(self, Event: Any) -> None:  # noqa: N803 -- UNO signature
        self.event = Event


def query_dispatch_state(uno_ctx: Any, frame: Any, command: str) -> Any:
    """Return the FeatureStateEvent for *command* on *frame*, or None.

    ``SfxBaseController::queryDispatch`` matches on ``aURL.Protocol == ".uno:"``,
    which requires ``parseStrict``. ``SfxDispatchController_Impl::addStatusListener``
    calls ``QueryState`` and delivers ``statusChanged`` synchronously
    (``sfx2/source/control/unoctitm.cxx``).
    """
    url = uno.createUnoStruct("com.sun.star.util.URL")
    url.Complete = command
    transformer = uno_ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.util.URLTransformer", uno_ctx
    )
    parsed, url = transformer.parseStrict(url)
    if not parsed:
        return None
    dispatch = frame.queryDispatch(url, "", 0)
    if dispatch is None:
        return None

    listener = _StatusCapture()
    dispatch.addStatusListener(listener, url)
    try:
        return listener.event
    finally:
        dispatch.removeStatusListener(listener, url)


def controller_alive(controller: Any) -> bool:
    """Pruning must never raise: uno_read re-raises real disposal."""
    try:
        return controller.getModel() is not None
    except Exception:
        return False


def install_view_doc_listener(
    ctx: Any,
    register_controller: Callable[[Any], None],
    log_label: str,
    *,
    on_unload: Callable[[Any], None] | None = None,
) -> Any:
    """Attach a global listener that invokes register_controller on view/load events.

    When on_unload is provided, OnUnload events pass the document model to that callback.
    """
    try:
        class _NewDocListener(BaseDocumentEventListener):
            def on_document_event(self, Event: Any) -> None:  # noqa: N803 -- UNO signature
                name = Event.EventName
                if name == "OnUnload":
                    if on_unload is None:
                        return
                    controller = Event.ViewController
                    model = None
                    if controller is not None:
                        try:
                            model = controller.getModel()
                        except Exception:
                            model = None
                    if model is None:
                        model = Event.Source
                    on_unload(model)
                    return
                if name not in ("OnViewCreated", "OnLoadFinished", "OnLoad", "OnNew"):
                    return
                # Prefer the event's own controller: it is guaranteed attached to the view
                # shell (OnViewCreated is broadcast after attach), while getCurrentController
                # can race and yield a controller whose registration is a silent no-op.
                controller = Event.ViewController
                if controller is not None:
                    register_controller(controller)
                    return
                source = Event.Source
                if source is not None:
                    register_controller(source.getCurrentController())

        smgr = ctx.getServiceManager()
        broadcaster = smgr.createInstanceWithContext("com.sun.star.frame.GlobalEventBroadcaster", ctx)
        listener = _NewDocListener()
        broadcaster.addDocumentEventListener(listener)
        log.debug("%s: global doc-event listener attached", log_label)
        return listener
    except Exception:
        log.warning("%s: doc-event listener install failed", log_label, exc_info=True)
        return None
