"""File selection for LibreHarper OXT (Harper grammar only; no chat/Calc/venv worker)."""

from __future__ import annotations

import os

# vendor/ package dirs copied into plugin/lib/ (config JSON repair).
LIBREHARPER_VENDOR_PACKAGES: frozenset[str] = frozenset({"json_repair"})

LIBREHARPER_WRITER_INIT = '''\
"""Slim writer package init for LibreHarper (no Writer tool registration)."""
'''

LIBREHARPER_DOC_INIT = '''\
"""Slim doc package init for LibreHarper (udprops only; no CommonModule tools)."""
'''

LIBREHARPER_CLIENT_INIT = '''\
"""Empty client package for LibreHarper (no LLM / embeddings package imports)."""
'''

# WriterAgent owns the chat sidebar. LibreHarper must never ship or register
# ChatPanelFactory / WriterAgentDeck / ChatPanelDialog (headed Impress QA:
# LO resolved XDL into LibreHarper.oxt which has no ChatPanelDialog.xdl).
LIBREHARPER_FORBIDDEN_CHAT_UI_MARKERS: tuple[str, ...] = (
    "ChatPanelFactory",
    "WriterAgentDeck",
    "ChatPanelDialog",
    "plugin/chatbot/panel_factory.py",
    "registry/org/openoffice/Office/UI/Factories.xcu",
    "registry/org/openoffice/Office/UI/Sidebar.xcu",
)


def is_libreharper_forbidden_chat_ui(path: str) -> bool:
    """True if *path* would register or ship WriterAgent ChatPanel UI."""
    norm = _norm(path)
    return any(marker in norm for marker in LIBREHARPER_FORBIDDEN_CHAT_UI_MARKERS)


# Explicit files for the Harper-only Linguistic2 proofreader OXT.
LIBREHARPER_PLUGIN_FILES: tuple[str, ...] = (
    "plugin/__init__.py",
    "plugin/version.py",
    "plugin/framework/__init__.py",
    "plugin/framework/config.py",
    # config.py does ``from plugin.framework import config_schema, keystore`` at import time.
    "plugin/framework/config_schema.py",
    "plugin/framework/keystore.py",
    "plugin/framework/constants.py",
    "plugin/framework/deal_shim.py",
    "plugin/framework/errors.py",
    "plugin/framework/grammar_rule_ids.py",
    "plugin/framework/json_utils.py",
    "plugin/framework/i18n.py",
    "plugin/framework/event_bus.py",
    "plugin/framework/url_utils.py",
    "plugin/framework/thread_guard.py",
    # chatbot/__init__.py (WriterAgent, dual-install via plugin.extend_path) imports
    # ModuleBase. make deploy-harper leaves WriterAgent installed, and
    # plugin.framework is a regular package — LibreHarper's copy wins if it is
    # first on plugin.__path__. Omitting this file is the
    # "No module named 'plugin.framework.module_base'" update-check miss.
    "plugin/framework/module_base.py",
    "plugin/framework/module_graph.py",
    "plugin/framework/uno_bootstrap.py",
    "plugin/framework/log_redaction.py",
    "plugin/framework/logging.py",
    "plugin/framework/process_global.py",
    "plugin/framework/uno_context.py",
    # uno_context.iter_open_models imports is_scratch_document at call time.
    "plugin/framework/scratch_writer.py",
    "plugin/framework/blocking_wait.py",
    "plugin/framework/vcl_pumping.py",
    "plugin/framework/worker_pool.py",
    # harper.py and grammar_work_queue.py register their quit hooks at import;
    # LibreHarper installs no terminate listener, so they never run there.
    "plugin/framework/quit_hooks.py",
    # harper.py imports ManagedSubprocess at load; the LibreHarper import-closure test requires this file.
    "plugin/framework/managed_subprocess.py",
    # managed_subprocess.py imports scrub_subprocess_env at load time.
    "plugin/framework/subprocess_env.py",
    "plugin/framework/async_drain_guard.py",
    "plugin/framework/queue_executor.py",
    "plugin/framework/dev_build.py",
    "plugin/framework/send_cancellation.py",
    "plugin/framework/llm_lanes.py",
    "plugin/framework/uno_listeners.py",
    "plugin/framework/client/requests.py",
    # requests.py does ``from .http_transport import ...`` at import time.
    # unopkg add executes that module; omitting the shared transport fails
    # install the same way a missing client/errors.py did.
    "plugin/framework/client/http_transport.py",
    # http_transport.py does ``from . import http_security``, and requests.py imports origin_and_path from it.
    "plugin/framework/client/http_security.py",
    # client/__init__.py is stubbed by slim_libreharper_package_inits and required by missing_module_level_plugin_imports.
    "plugin/framework/client/__init__.py",
    # requests.py calls LocalHttpsCertificateFallback for local HTTPS retries.
    "plugin/framework/client/request_controls.py",
    # requests.py does ``from .errors import format_http_error_response``.
    "plugin/framework/client/errors.py",
    # errors.py does ``from .responses_shim import responses_failed_message``.
    "plugin/framework/client/responses_shim.py",
    # responses_shim.py imports its pure helpers from shim_helpers.py.
    "plugin/framework/client/shim_helpers.py",
    "plugin/framework/client/ssl_helpers.py",
    "plugin/framework/client/provider_detection.py",
    "plugin/chatbot/dialogs.py",
    "plugin/chatbot/extension_update_check.py",
    "plugin/doc/udprops.py",
    "plugin/scripting/__init__.py",
    "plugin/scripting/sandbox.py",
    "plugin/scripting/venv/__init__.py",
    "plugin/writer/locale/__init__.py",
    "plugin/writer/locale/ai_grammar_proofreader.py",
    "plugin/writer/locale/harper.py",
    "plugin/writer/locale/harper_binary.py",
    "plugin/writer/locale/harper_proofreader.py",
    "plugin/writer/locale/locale_abbrev.py",
    "plugin/writer/locale/grammar_work_queue.py",
    "plugin/writer/locale/grammar_proofread_cache.py",
    "plugin/writer/locale/grammar_proofread_locale.py",
    "plugin/writer/locale/grammar_proofread_text.py",
    "plugin/writer/locale/grammar_proofread_json.py",
    "plugin/writer/locale/grammar_persistence.py",
    "plugin/writer/locale/grammar_ignore_rules.py",
    "plugin/writer/locale/grammar_obs.py",
    "plugin/writer/locale/grammar_settings.py",
    "plugin/writer/locale/grammar_worker.py",
    "plugin/contrib/__init__.py",
    "plugin/contrib/lsp/__init__.py",
    "plugin/contrib/lsp/json_rpc_framing.py",
    "plugin/contrib/lsp/position_codec.py",
    "plugin/contrib/lsp/README.md",
    "plugin/contrib/pooch/__init__.py",
    "plugin/contrib/pooch/core.py",
    "plugin/contrib/pooch/downloaders.py",
    "plugin/contrib/pooch/hashes.py",
    "plugin/contrib/pooch/processors.py",
    "plugin/contrib/pooch/utils.py",
    "plugin/contrib/pooch/README.md",
)


def _norm(path: str) -> str:
    return path.replace(os.sep, "/")


def collect_libreharper_plugin_paths(base_dir: str) -> list[str]:
    """Return project-relative plugin paths to copy into the LibreHarper bundle."""
    found: set[str] = set()
    for rel in LIBREHARPER_PLUGIN_FILES:
        full = os.path.join(base_dir, rel)
        if not os.path.isfile(full):
            raise FileNotFoundError("LibreHarper bundle missing required plugin file: %s" % rel)
        found.add(_norm(rel))
    return sorted(found)


def iter_libreharper_vendor_packages(vendor_dir: str) -> list[str]:
    """Return vendor/ top-level package directory names to copy into LibreHarper plugin/lib/."""
    if not os.path.isdir(vendor_dir):
        raise FileNotFoundError(
            "LibreHarper vendor missing required packages under %s: %s (run: make vendor)"
            % (vendor_dir, ", ".join(sorted(LIBREHARPER_VENDOR_PACKAGES)))
        )
    found: list[str] = []
    for entry in sorted(os.listdir(vendor_dir)):
        if entry.endswith(".dist-info") or entry.startswith(("_", ".")):
            continue
        src_path = os.path.join(vendor_dir, entry)
        if not os.path.isdir(src_path):
            continue
        if entry in LIBREHARPER_VENDOR_PACKAGES:
            found.append(entry)
    missing = sorted(LIBREHARPER_VENDOR_PACKAGES - set(found))
    if missing:
        raise FileNotFoundError(
            "LibreHarper vendor missing required packages under %s: %s (run: make vendor)"
            % (vendor_dir, ", ".join(missing))
        )
    return found


def slim_libreharper_package_inits(bundle_plugin_dir: str) -> None:
    """Replace heavy package __init__ files with stubs for the Harper-only OXT."""
    writer_init = os.path.join(bundle_plugin_dir, "writer", "__init__.py")
    # Tip: newline="\n" keeps the stubs byte-identical in OXTs built on Windows.
    os.makedirs(os.path.dirname(writer_init), exist_ok=True)
    with open(writer_init, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(LIBREHARPER_WRITER_INIT)

    doc_init = os.path.join(bundle_plugin_dir, "doc", "__init__.py")
    os.makedirs(os.path.dirname(doc_init), exist_ok=True)
    with open(doc_init, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(LIBREHARPER_DOC_INIT)

    client_dir = os.path.join(bundle_plugin_dir, "framework", "client")
    os.makedirs(client_dir, exist_ok=True)
    with open(os.path.join(client_dir, "__init__.py"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(LIBREHARPER_CLIENT_INIT)

    # scripting/venv stays a package so optional empty package layout matches WriterAgent.
    venv_init = os.path.join(bundle_plugin_dir, "scripting", "venv", "__init__.py")
    if not os.path.isfile(venv_init):
        with open(venv_init, "w", encoding="utf-8", newline="\n") as fh:
            fh.write('"""Empty venv package stub (LibreHarper; Harper lives under writer.locale)."""\n')
