#!/usr/bin/env python3
# WriterAgent - Python Compute Service Formula Worker
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Standalone worker subprocess for formula and general sandboxed Python execution.

Runs in an isolated process to isolate memory, GIL, and allow hard SIGKILL
termination on hangs/timeouts without affecting the master HTTP server.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from typing import Any


# Ensure repo root is on sys.path
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from compute_service import error_codes as ec
from compute_service.config import DEFAULT_SETTINGS
from compute_service.json_egress import normalize_execute_response
from compute_service.json_forward import json_forward_envelope
from compute_service.worker_stdio import run_compute_worker
from plugin.framework.child_runtime import error_dict
from plugin.scripting.session_key import SessionKey, SessionKind

from plugin.framework.uno_bootstrap import register_alias_importer

# Sandboxed writeragent.scripting.* imports need AliasImporter on sys.meta_path;
# install_alias_authorizer alone only wires the sandbox gate.
register_alias_importer()

# ast sandboxing is loaded lazily on the first execution so the ready
# handshake is not spent on that graph with an empty stderr.

# Do not load the Cython accelerator here. The compute payload is JSON-forward
# (worker json.loads data_json / dumps result_json once). There is no
# split_grid field on this pipe. Cython flatten stays on the LibrePy host.


def _handle_request(req: dict[str, Any]) -> dict[str, Any]:
    req_id = req.get("id")
    action = req.get("action")

    if action == "check_dependencies":
        packages = req["packages"]
        missing: list[str] = []
        # find_spec locates a package without importing it. Importing
        # scipy and pandas here cost startup time for a check that
        # only needs to know they are installed. A dotted name imports its
        # parent and raises when that parent is missing, so keep the except.
        for pkg in packages:
            try:
                if importlib.util.find_spec(str(pkg)) is None:
                    missing.append(str(pkg))
            except Exception:
                missing.append(str(pkg))
        if missing:
            return error_dict(
                ec.MISSING_DEPENDENCIES,
                f"Missing required dependencies in worker environment: {', '.join(missing)}",
                req_id=req_id,
                missing=missing,
            )
        return {"id": req_id, "status": "ok"}

    if action == "reset_session":
        session_id = req.get("session_id")
        if session_id and isinstance(session_id, str):
            # imported per request: the sandbox graph is heavy and loads after the ready handshake
            from plugin.scripting.venv.venv_sandbox import reset_sandbox_session

            res = reset_sandbox_session(session_id)
            if req_id is not None:
                res["id"] = req_id
            return res
        return {"id": req_id, "status": "ok"}

    session_id = req.get("session_id")
    # The pool sends a session id only for a sticky call; isolated calls carry None.
    use_session: str | None = session_id if isinstance(session_id, str) and session_id else None

    # Geometric recalc resets the shared namespace to its post-init state on the first cell of a pass
    # without re-running init_script: SESSIONS keeps the untouched {session_id}:init executor, and
    # clearing seeded_digest makes seed_shared re-copy shallow references. This runs before any
    # validation so every reply from a worker that received reset_to_init means the reset happened
    # (unless the sandbox import itself is broken); formula_mirror disarms reset_to_init on that guarantee.
    if req.get("reset_to_init") and use_session is not None:
        # imported per request: the sandbox graph is heavy and loads after the ready handshake
        from plugin.scripting.venv.venv_sandbox import SESSIONS

        executor = SESSIONS.executor(use_session)
        if executor is not None:
            executor.state.clear()
            executor.state["__name__"] = "__main__"
            executor.custom_tools.clear()
            SESSIONS.set_seeded_digest(use_session, "")

    code = req.get("code")
    if not code or not isinstance(code, str):
        return json_forward_envelope(
            error_dict(
                ec.MISSING_CODE,
                "Missing or invalid 'code' parameter",
                req_id=req_id,
                stdout="",
            ),
            req_id=req_id,
            session_reset=False,
            namespace_created=False,
        )

    timeout_sec = req.get("timeout_sec")
    init_script = req.get("init_script")

    try:
        raw_data = req.get("data_json")
        data = None if raw_data is None else json.loads(raw_data)

        # Lazy import to avoid loading the heavy sandbox graph at module load time.
        from plugin.scripting.venv.sandbox_request import SandboxRequest
        from plugin.scripting.venv.venv_sandbox import run_sandboxed_code

        eff_timeout = DEFAULT_SETTINGS.default_timeout_sec if timeout_sec is None else timeout_sec

        # A shared request always names its init session: the kit sends init_script on
        # every execute while the document has one, so a missing or blank script means
        # it was removed and the sandbox drops the old init and the session it seeded.
        # Isolated init keys on the script hash, so a changed script is a new snapshot.
        init_code = init_script if isinstance(init_script, str) and init_script.strip() else None
        init_hash: str | None = None
        init_sid: str | None = None
        if use_session is not None:
            init_sid = SessionKey.parse(use_session).with_init_suffix().wire()
        if init_code is not None:
            init_hash = hashlib.sha256(init_code.encode("utf-8")).hexdigest()
            if init_sid is None:
                init_sid = SessionKey.of(SessionKind.ISOLATED, init_hash).with_init_suffix().wire()

        # Output is JSON: force="never" keeps grids as native lists so large ints stay exact.
        req_obj = SandboxRequest(
            code=code,
            data=data,
            session_id=use_session,
            timeout_sec=eff_timeout,
            init_script=init_code,
            init_session_id=init_sid,
            init_script_hash=init_hash,
            sandbox_policy={"compiled": bool(req.get("compiled", True))},
            one_figure=True,
            # Absent or empty uses this process's default. The pool sends the configured list.
            image_formats=tuple(req.get("image_formats") or DEFAULT_SETTINGS.image_formats),
            calc_settings=req.get("calc_settings") if isinstance(req.get("calc_settings"), dict) else None,
        )
        raw = run_sandboxed_code(req_obj, force="never")

        created = bool(raw.pop("namespace_created", None))
        is_timeout = raw.get("code") == ec.EXECUTION_TIMEOUT
        res = normalize_execute_response(raw)
        if req_id is not None:
            res["id"] = req_id
        env = json_forward_envelope(res, req_id=req_id, session_reset=bool(req.get("expect_namespace")) and created, namespace_created=created)
        if is_timeout:
            env["code"] = ec.EXECUTION_TIMEOUT
        return env
    except Exception as exc:
        # A worker fault carries no traceback: format_exc would put server paths on
        # the kit wire. Only json_egress forwards the sandbox's user-frame traceback.
        return json_forward_envelope(
            error_dict(ec.WORKER_EXECUTION_ERROR, str(exc), req_id=req_id, stdout=""),
            req_id=req_id,
            session_reset=False,
            namespace_created=False,
        )


def main() -> int:
    return run_compute_worker(_handle_request)


if __name__ == "__main__":
    raise SystemExit(main())
