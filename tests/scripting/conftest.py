"""Shared fixtures for scripting unit tests."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _no_live_doc_for_help(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep wa.help() document-free by default so mock uno does not inject a fake canvas header."""
    import plugin.scripting.host_rpc as host_rpc

    monkeypatch.setattr(host_rpc, "get_ctx", lambda: None)


@pytest.fixture
def alias_import_state():
    """Save and restore sys.meta_path and writeragent.* sys.modules entries."""
    prev_meta_path = list(sys.meta_path)
    prev_wa = {
        key: mod
        for key, mod in sys.modules.items()
        if key == "writeragent" or key.startswith("writeragent.")
    }
    try:
        yield prev_wa
    finally:
        sys.meta_path[:] = prev_meta_path
        for key in list(sys.modules):
            if key == "writeragent" or key.startswith("writeragent."):
                if key in prev_wa:
                    sys.modules[key] = prev_wa[key]
                else:
                    del sys.modules[key]


@pytest.fixture(params=["walker", "compiled"])
def both_engines(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the test once on each ``=PY()`` engine. On the walker, a request for the compiled engine gets the walker too."""
    from plugin.scripting.venv import venv_sandbox

    if request.param == "walker":
        monkeypatch.setattr(venv_sandbox, "CompiledPythonExecutor", venv_sandbox.LocalPythonExecutor)
