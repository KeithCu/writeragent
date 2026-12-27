# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO job that runs edit checks inside soffice, on its main thread.

Every UNO call from another process is a round trip, so the same checks are many
times faster in here (``docs/tests/document-fuzzing-speed.md``). :mod:`tests.edit_checks.run`
loads this file through ``com.sun.star.loader.Python``, stays outside as the
watchdog, and calls :meth:`EditCheckWorker.execute` once per step. The job keeps one
``DocSession`` or ``FileSession``, so documents and first snapshots live across calls.

LibreOffice's ``pythonloader.py`` leaves this module out of ``sys.modules``, which
breaks ``@dataclass`` on Python 3.14, so no dataclasses may be defined here.
"""

from __future__ import annotations

import json
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

import unohelper
from com.sun.star.awt import XCallback
from com.sun.star.task import XJob

IMPL_NAME = "org.extension.writeragent.tests.EditCheckWorker"
REPO_ROOT = str(Path(__file__).resolve().parents[2])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


_office_is_prepared = False


def _prepare_office(ctx: Any) -> None:
    """Set up soffice for edit checks, once: ``--shrink`` and restarts of a session create many jobs.

    Doing it for each job would wrap ``get_config`` and reinstall the office hooks again.
    """
    global _office_is_prepared
    if _office_is_prepared:
        return
    # In-function imports: see _MainThreadCall.notify.
    import plugin.testing_runner as tr
    from tests.edit_checks import run
    from tests.harness.vcl_main import set_on_vcl_main

    set_on_vcl_main()
    run.disable_review_mode()
    tr._rebootstrap_ctx(ctx)
    _office_is_prepared = True


class _MainThreadCall(unohelper.Base, XCallback):
    """Runs one request on soffice's main thread and records the reply."""

    def __init__(self, job: EditCheckWorker, request: dict[str, Any]) -> None:
        self.job = job
        self.request = request
        self.reply: dict[str, Any] = {}
        self.done = threading.Event()

    def notify(self, _data: Any) -> None:
        try:
            # In-function imports: they need the sys.path entry above, and this file
            # must load before the checkout is importable.
            from plugin.framework.queue_executor import install_from_environ

            # Every callback arrives on a new Python thread state (PyThreadAttach,
            # pyuno/source/module/pyuno_runtime.cxx), so name it the main thread each time.
            install_from_environ(designated=threading.current_thread())
            self.reply = self.job.dispatch(self.request)
        except BaseException as exc:
            self.reply = {"error": traceback.format_exc(), "head": f"{type(exc).__name__}: {exc}", "disposed": False}
        finally:
            self.done.set()


class EditCheckWorker(unohelper.Base, XJob):
    """Holds one check session and calls its methods on soffice's main thread."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.session: Any = None

    def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.session is None:
            # In-function import: see _MainThreadCall.notify.
            from tests.edit_checks import run

            _prepare_office(self.ctx)
            session_class = {"doc": run.DocSession, "file": run.FileSession}[request["kind"]]
            self.session = session_class(self.ctx, **request["init"])
        return getattr(self.session, request["method"])(*request["args"])

    def execute(self, args: Any) -> str:
        call = _MainThreadCall(self, json.loads({a.Name: a.Value for a in args}["request"]))
        poster = self.ctx.getServiceManager().createInstanceWithContext("com.sun.star.awt.AsyncCallback", self.ctx)
        poster.addCallback(call, None)
        # No timeout here: the outside watchdog owns it and kills soffice.
        call.done.wait()
        return json.dumps(call.reply)


g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(EditCheckWorker, IMPL_NAME, ("com.sun.star.task.Job",))
