# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared action dispatching and dialog helpers for main.py and main_core.py.

Concurrency: menu action names map to Python callables in
``_ACTION_HANDLERS``, filled during bootstrap (register_core_handlers,
register_common_handlers, and ChatbotModule.initialize), then only read when
the user picks a menu item. No lock. ``open_dialog_safely`` talks to
LibreOffice dialogs — call it from the UI thread, not from an HTTP or
LLM worker.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, ClassVar, cast

import unohelper
from com.sun.star.frame import DispatchDescriptor, XDispatch, XDispatchProvider
from com.sun.star.lang import XInitialization, XServiceInfo

from plugin.bootstrap import bootstrap_must_defer
from plugin.framework import i18n, uno_context
from plugin.framework.errors import UnoObjectError, best_effort, suppress_disposed
from plugin.framework.logging import log_exception
from plugin.framework.url_utils import matches_extension_dispatch_url

_ACTION_HANDLERS: dict[str, Callable[..., Any]] = {}
log = logging.getLogger(__name__)

_action_error_ui: Callable[[Any, str, str, BaseException], None] | None = None


def set_action_error_ui(fn: Callable[[Any, str, str, BaseException], None] | None) -> None:
    """Register action/dialog error UI; ``None`` clears."""
    global _action_error_ui
    _action_error_ui = fn


def _helper_parent_window(ctx: Any) -> Any:
    # get_desktop() returns None in the uno helper on purpose, so a
    # parentless msgbox would show nothing. ctx is soffice's context;
    # take the current frame window from Desktop on that ctx.
    desktop = ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.frame.Desktop", ctx
    )
    return desktop.getCurrentFrame().getContainerWindow()


def _show_helper_restart_message(ctx: Any, product_title: str) -> None:
    from plugin.chatbot.dialogs import msgbox

    msgbox(
        ctx,
        product_title,
        i18n._("Restart LibreOffice to finish installing the extension."),
        parent_window=_helper_parent_window(ctx),
    )


def _defer_ui_command(ctx: Any, run: Callable[[], None]) -> None:
    from plugin.framework.queue_executor import main as queue_main

    queue_main.set_context(ctx)
    # post parks the command when AsyncCallback cannot be created and
    # returns, so the menu click or shortcut would vanish unless this raises.
    if not queue_main.has_async_callback():
        raise RuntimeError("AsyncCallback unavailable")
    queue_main.post(run)


def _report_dispatch_error(ctx: Any, e: Exception) -> None:
    """Show the Dispatch Error box. This path does not need the bootstrap error-UI hook."""
    log_exception(e, context="Dispatch")
    try:
        from plugin.chatbot.dialogs import msgbox_with_report

        msgbox_with_report(
            ctx,
            i18n._("Dispatch Error"),
            str(e),
            reportable=True,
            report_title="Dispatch Error",
            report_extra=str(e),
        )
    except Exception:
        log.exception("dispatch error report failed")


def run_guarded_ui_command(ctx: Any, product_title: str, run: Callable[[], None]) -> None:
    """Run *run* after the helper-process and uninitialized-thread checks.

    Live .oxt install runs menu dispatch and XJobExecutor shortcuts in the
    uno helper, which has no VCL thread. A posted command comes back to a
    bridge worker thread in this process, never to a UI thread, so posting
    does not help. Bootstrap there can segfault even when
    ``on_python_main_thread()`` looks true.

    Menu dispatch and shortcut trigger can also arrive on a PyUNO Dummy
    thread when bootstrap has not completed. ``bootstrap_extension`` refuses
    that thread, so this posts *run* to LibreOffice's UI (VCL) thread.
    ``post`` is non-blocking: a synchronous host dispatch waiting on
    ``main.call`` would deadlock.

    Failures of the guard and of *run* go to ``_report_dispatch_error``, so a
    posted command's failure is not lost in the queue log and a shortcut that
    fails before bootstrap still shows a box.
    """

    def _run_and_report() -> None:
        try:
            run()
        except Exception as e:  # UNO boundary: posted menu or shortcut command
            _report_dispatch_error(ctx, e)

    try:
        if uno_context.desktop_create_is_unsafe():
            _show_helper_restart_message(ctx, product_title)
            return
        if bootstrap_must_defer():
            _defer_ui_command(ctx, _run_and_report)
            return
        _run_and_report()
    except Exception as e:  # UNO boundary: helper restart or defer
        _report_dispatch_error(ctx, e)


class ExtensionProtocolHandler(unohelper.Base, XDispatch, XDispatchProvider, XInitialization, XServiceInfo):
    EXTENSION_ID: ClassVar[str]
    IMPL_NAME: ClassVar[str]
    PRODUCT_TITLE: ClassVar[str]
    SERVICE_NAMES: ClassVar[tuple[str, ...]] = ("com.sun.star.frame.ProtocolHandler",)
    ctx: Any

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def initialize(self, aArguments: Any) -> None:
        pass

    def _run_dispatch(self, URL: Any) -> None:
        raise NotImplementedError

    def dispatch(self, URL: Any, Arguments: Any) -> None:
        run_guarded_ui_command(
            self.ctx,
            self.PRODUCT_TITLE,
            lambda: self._run_dispatch(URL),
        )

    def getImplementationName(self) -> str:
        return self.IMPL_NAME

    def supportsService(self, ServiceName: str) -> bool:
        return ServiceName in self.SERVICE_NAMES

    def getSupportedServiceNames(self) -> tuple[str, ...]:
        return self.SERVICE_NAMES

    def queryDispatch(self, URL: Any, TargetFrameName: str, SearchFlags: int) -> XDispatch:  # pyright: ignore[reportIncompatibleMethodOverride]
        if matches_extension_dispatch_url(URL, self.EXTENSION_ID):
            return cast("XDispatch", self)
        return cast("XDispatch", cast("object", None))

    def queryDispatches(self, Requests: tuple[DispatchDescriptor, ...]) -> tuple[XDispatch, ...]:  # pyright: ignore[reportIncompatibleMethodOverride]
        return tuple(self.queryDispatch(r.FeatureURL, r.FrameName, r.SearchFlags) for r in Requests)

    def addStatusListener(self, Control: Any, URL: Any) -> None:
        pass

    def removeStatusListener(self, Control: Any, URL: Any) -> None:
        pass


def register_action_handler(module_name: str, action_name: str, handler_func: Callable[..., None]) -> None:
    """Register an action handler; must accept the sidebar frame (menus pass no args — use ``frame=None``)."""
    _ACTION_HANDLERS[f"{module_name}.{action_name}"] = handler_func


def get_action_handler(command: str) -> Callable[..., Any] | None:
    """Get a registered action handler by command string."""
    return _ACTION_HANDLERS.get(command)


def get_static_menu_text(command: str) -> str | None:
    """Return the translated static menu title for *command* from plugin._manifest, or None.

    Titles are translated at lookup because the locale is not ready at import.
    Returning None keeps the en-US Addons.xcu string; a raw English literal would
    overwrite the catalog.
    """
    dot = command.find(".")
    if dot <= 0:
        return None
    mod_name, action = command[:dot], command[dot + 1 :]

    # Generated at build time; loaded at lookup so imports work before manifest generation.
    from plugin._manifest import MENU_TITLES, MODULES

    text: str | None = None
    for m in cast("list[dict[str, Any]]", MODULES):
        if m.get("name") == mod_name:
            text = cast("dict[str, str]", m.get("action_titles", {})).get(action)
            break
    if text is None:
        text = cast("dict[str, str]", MENU_TITLES).get(command)
    if text is not None:
        return i18n._(text)
    return None


def get_menu_label(command: str) -> str:
    """Return the translated display label for *command*, falling back to *command* if lookup fails."""
    # Popup menus still need a string if _manifest is missing or lookup raises.
    return best_effort(lambda: get_static_menu_text(command), f"menu label for {command}") or command


def _show_error_report(ctx: Any, detail: str, report_title: str, exc: BaseException) -> None:
    ui = _action_error_ui
    if ui is None:
        log.warning("action error UI is not registered (%s): %s", report_title, detail)
        return
    try:
        ui(ctx, detail, report_title, exc)
    except Exception:
        log.exception("action error UI callback failed")


def report_action_failure(command: str, exc: BaseException) -> None:
    """Report an action handler exception via dialog and logging."""
    log.exception("Action %s failed", command)
    detail = f"{command} failed: {exc}"
    _show_error_report(uno_context.get_ctx(), detail, command, exc)


def open_dialog_safely(dialog_func: Callable[..., Any], error_msg: str, *args: Any, **kwargs: Any) -> None:
    """Safely open a dialog with standardized error handling and reporting."""
    try:
        with suppress_disposed("dialog opening", suppress_all=False):
            dialog_func(uno_context.get_ctx(), *args, **kwargs)
    except UnoObjectError as e:
        log.warning("UNO error opening dialog: %s", e.message)
    except Exception as e:
        log.exception("%s", error_msg)
        # error_msg is a caller sentence, not a catalog msgid. Do not pass it through _().
        detail = f"{error_msg}: {e}"
        _show_error_report(uno_context.get_ctx(), detail, error_msg, e)
