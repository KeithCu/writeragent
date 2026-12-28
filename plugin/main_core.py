# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""LibrePy UNO bootstrap: scientific Python menus and =PY() without chat/MCP."""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, Any, ClassVar

_ext_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ext_root not in sys.path:
    sys.path.insert(0, _ext_root)

from plugin.framework.uno_bootstrap import ensure_plugin_on_path

ensure_plugin_on_path(
    __file__,
    levels_up=2,
    also_add_plugin_dir=True,
    also_add_lib=True,
    also_add_vendor=True,
)

import unohelper

if TYPE_CHECKING:
    from com.sun.star.util import URL as UnoURL

from plugin.framework.logging import init_logging, log_exception
from plugin.framework.constants import EXTENSION_ID_LIBREPY
from plugin.framework.queue_executor import MainThread, main as queue_main
from plugin.framework.url_utils import dispatch_command_from_url

EXTENSION_ID = EXTENSION_ID_LIBREPY

log = logging.getLogger(__name__)

from plugin.bootstrap import (
    bootstrap_extension,
    bootstrap_initialized,
    clear_bootstrap_error,
    MainBootstrapJob as BaseMainBootstrapJob,
    mark_initialized,
)
from plugin.framework.main_shared import (
    ExtensionProtocolHandler,
    get_action_handler,
    open_dialog_safely,
    register_action_handler,
    report_action_failure,
)
from plugin.menu_handlers import register_common_handlers


def _register_librepy_handlers() -> None:
    def _open_settings(frame: Any = None) -> None:
        from plugin.librepy.settings import open_librepy_settings

        open_dialog_safely(open_librepy_settings, "Failed to open settings")

    register_action_handler("main", "settings", _open_settings)
    register_common_handlers()


def _librepy_bootstrap_finish(ctx: Any) -> None:
    from plugin.framework.queue_executor import Policy, main

    _register_librepy_handlers()
    if main.policy is not Policy.eval_harness:
        # Pre-arm webview probe for Monaco only outside headless eval harness.
        try:
            from plugin.scripting.editor_host import arm_webview_probe_at_startup

            arm_webview_probe_at_startup()
        except Exception:
            log.exception("bootstrap: failed to arm webview probe at startup")
    mark_initialized()
    clear_bootstrap_error()


def bootstrap(ctx: Any | None = None) -> None:
    bootstrap_extension(
        ctx,
        extension_id=EXTENSION_ID,
        finish=_librepy_bootstrap_finish,
    )


def _bootstrap_and_schedule_update(ctx: Any) -> None:
    try:
        bootstrap(ctx)
        from plugin.chatbot.extension_update_check import schedule_extension_update_check_once

        schedule_extension_update_check_once(ctx, EXTENSION_ID)
    except Exception:
        log.exception("LibrePy bootstrap failed")


def _run_startup(ctx: Any) -> None:
    try:
        init_logging(ctx)
    except Exception:
        log.exception("LibrePy init_logging failed")
    _bootstrap_and_schedule_update(ctx)


def _dispatch_command(command: str, ctx: Any | None = None) -> None:
    bootstrap(ctx)
    handler = get_action_handler(command)
    if handler:
        try:
            handler()
        except Exception as e:
            report_action_failure(command, e)
        return
    log.warning("Unhandled LibrePy command: %s", command)


class MainBootstrapJob(BaseMainBootstrapJob):
    def init_logging(self, ctx: Any) -> None:
        init_logging(ctx)

    def on_start(self, ctx: Any) -> None:
        _bootstrap_and_schedule_update(ctx)

    def trigger(self, Event: str) -> None:
        _run_startup(self.ctx)
        if Event and "." in Event:
            _dispatch_command(Event.removeprefix("plugin."), self.ctx)


class DispatchHandler(ExtensionProtocolHandler):
    EXTENSION_ID: ClassVar[str] = EXTENSION_ID
    IMPL_NAME: ClassVar[str] = f"{EXTENSION_ID}.DispatchHandler"

    def _report_dispatch_error(self, command: str, e: Exception) -> None:
        log_exception(e, context="LibrePy dispatch")
        try:
            report_action_failure(command, e)
        except Exception:
            log.exception("LibrePy dispatch error report failed")

    def _run_dispatch(self, command: str, url: UnoURL) -> None:
        """Bootstrap LibrePy if needed, then run one menu command."""
        try:
            init_logging(self.ctx)
            log.debug(
                "LibrePy dispatch: command=%r complete=%r path=%r",
                command,
                url.Complete,
                url.Path,
            )
            _dispatch_command(command, self.ctx)
        except Exception as e:
            self._report_dispatch_error(command, e)

    def dispatch(self, URL: UnoURL, Arguments: Any) -> None:
        command = dispatch_command_from_url(URL)
        try:
            # _dispatch_command bootstraps LibrePy, and bootstrap_extension
            # refuses Dummy-* threads. Post the command to the Python main
            # thread when startup has not finished. post is non-blocking so a
            # synchronous host dispatch cannot deadlock on main.call.
            if not bootstrap_initialized() and not MainThread.on_python_main_thread():
                queue_main.set_context(self.ctx)
                queue_main.post(lambda: self._run_dispatch(command, URL), bound_scope=None)
                return
            self._run_dispatch(command, URL)
        except Exception as e:
            self._report_dispatch_error(command, e)


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(
    MainBootstrapJob,
    f"{EXTENSION_ID}.Main",
    ("com.sun.star.task.Job",),
)
g_ImplementationHelper.addImplementation(DispatchHandler, DispatchHandler.IMPL_NAME, DispatchHandler.SERVICE_NAMES)
