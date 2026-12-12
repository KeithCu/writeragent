# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Dispatch Python tool calls from user scripts to LibreOffice host or worker pipe."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from plugin.framework import ipc

if TYPE_CHECKING:
    from types import ModuleType

ROLE_HOST = "host"
ROLE_WORKER = "worker"
ROLE_COMPUTE = "compute"


def writeragent_api_module() -> ModuleType | None:
    """The generated ``writeragent_api`` proxy module, or ``None`` when this build omits it.

    LibrePy and the compute bundle omit the proxy. Callers treat ``None`` as
    no domain scoping and no script API catalog.
    """
    try:
        import plugin.scripting.writeragent_api as api
    except ImportError:
        return None
    return api

_process_role: str | None = None


def set_process_role(role: str | None) -> None:
    """Set process role override ('host', 'worker', or 'compute')."""
    global _process_role
    _process_role = role


def get_process_role() -> str:
    """Return process role ('host', 'worker', or 'compute')."""
    if _process_role is not None:
        return _process_role
    if os.environ.get("WRITERAGENT_COMPUTE_WORKER") == "1":
        return ROLE_COMPUTE
    if os.environ.get("WRITERAGENT_IS_WORKER") == "1":
        return ROLE_WORKER
    return ROLE_HOST


def _plain_tool_args(tool_name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Convert worker tool arguments to plain Python types before Pickle5 IPC.

    The host decodes tool_call frames with an allowlisted unpickler, so any
    unconverted numpy/pandas/custom value kills the worker turn. A DataFrame
    becomes the same grid a returned DataFrame spills via result_to_calc_grid.
    """
    # Lazy: venv tier; only the worker needs it, and to_wire imports numpy/pandas when installed.
    from plugin.scripting.calc_range import CalcRange, result_to_calc_grid
    from plugin.scripting.venv.to_wire import to_wire

    out: dict[str, Any] = {}
    for name, value in kwargs.items():
        # A range is its grid, also at 1x1: list parameters reject a bare scalar.
        plain = value.values if isinstance(value, CalcRange) else value
        try:
            out[name] = result_to_calc_grid(to_wire(plain, force="never"))
        except ValueError as exc:
            raise ValueError(f"{tool_name}: argument {name!r}: {exc}") from exc
    return out


def call_host_tool(tool_name: str, **kwargs: Any) -> Any:
    """Call a host tool either in-process or over the IPC pipe to LibreOffice.

    Strips None kwargs so tool defaults apply. Worker calls convert arguments
    through ``to_wire(force="never")`` and ``result_to_calc_grid`` before IPC.
    """
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    role = get_process_role()
    if role == ROLE_COMPUTE:
        raise RuntimeError("WriterAgent document tools are not available in the Python compute service.")
    if role == ROLE_WORKER:
        return ipc.exchange_tool_call(tool_name, _plain_tool_args(tool_name, kwargs))

    try:
        # Lazy (cycle): host_rpc imports host_tool_call at module level.
        from plugin.scripting.host_rpc import execute_tool

        return execute_tool(tool_name, kwargs, caller="script")
    except Exception as e:
        code = getattr(e, "code", None)
        err = RuntimeError(f"Failed to execute tool in-process: {e}")
        if code is not None:
            setattr(err, "code", code)
        raise err from e
