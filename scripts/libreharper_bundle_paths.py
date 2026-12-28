"""File selection for LibreHarper OXT (Harper grammar only; no chat/Calc/venv worker)."""

from __future__ import annotations

import ast
import io
import os
import tokenize

# vendor/ package dirs copied into plugin/lib/ (config JSON repair).
LIBREHARPER_VENDOR_PACKAGES: frozenset[str] = frozenset({"json_repair"})

# Staged OXT package name. The source tree stays ``plugin``; the build renames
# the copy so LibreOffice can load LibreHarper beside LibrePy or WriterAgent.
LIBREHARPER_PACKAGE_NAME = "libreharper_plugin"
_OLD_PACKAGE_NAME = "plugin"

LIBREHARPER_PACKAGE_INIT = '''\
"""LibreHarper top-level package."""
'''

LIBREHARPER_WRITER_INIT = '''\
"""Slim writer package init for LibreHarper (no Writer tool registration)."""
'''

LIBREHARPER_DOC_INIT = '''\
"""Slim doc package init for LibreHarper (udprops only; no CommonModule tools)."""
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
    # harper.py arms DeadlineThread so PROOFREAD_AGAIN waits until the walk that got None is over.
    "plugin/framework/stream_batch.py",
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
    # client/__init__.py is docstring-only and required by missing_module_level_plugin_imports.
    "plugin/framework/client/__init__.py",
    # requests.py calls LocalHttpsCertificateFallback for local HTTPS retries.
    "plugin/framework/client/request_controls.py",
    # requests.py does ``from .errors import format_http_error_response``.
    "plugin/framework/client/errors.py",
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

    # scripting/venv stays a package so optional empty package layout matches WriterAgent.
    venv_init = os.path.join(bundle_plugin_dir, "scripting", "venv", "__init__.py")
    if not os.path.isfile(venv_init):
        with open(venv_init, "w", encoding="utf-8", newline="\n") as fh:
            fh.write('"""Empty venv package stub (LibreHarper; Harper lives under writer.locale)."""\n')


def _is_plugin_module_string(value: str) -> bool:
    """True when *value* is the package name or a dotted ``plugin.…`` module path."""
    if value in (_OLD_PACKAGE_NAME, _OLD_PACKAGE_NAME + "."):
        return True
    prefix = _OLD_PACKAGE_NAME + "."
    if not value.startswith(prefix):
        return False
    rest = value[len(prefix) :]
    return bool(rest) and all(part.isidentifier() for part in rest.split("."))


def _rename_plugin_module_string(value: str) -> str:
    if value == _OLD_PACKAGE_NAME:
        return LIBREHARPER_PACKAGE_NAME
    if value == _OLD_PACKAGE_NAME + ".":
        return LIBREHARPER_PACKAGE_NAME + "."
    return LIBREHARPER_PACKAGE_NAME + value[len(_OLD_PACKAGE_NAME) :]


def _line_offsets(source: str) -> list[int]:
    # tokenize counts only \n as a line break. str.splitlines also breaks at
    # form feed, U+0085, U+2028 and others, which would shift later replacements.
    offsets = [0]
    for line in source.split("\n"):
        offsets.append(offsets[-1] + len(line) + 1)
    return offsets


def rewrite_plugin_package_source(source: str) -> str:
    """Rename ``plugin`` package references in Python source using token positions.

    Comments, messages, and filesystem paths stay as written. Import names and
    module-path strings ("plugin", "plugin.", "plugin.foo") change.
    """
    offsets = _line_offsets(source)
    replacements: list[tuple[int, int, str]] = []
    # import_path: reading a module path after ``import`` or ``from``.
    # from_import: after ``from <path> import``, names are attributes, not the package.
    state = "normal"
    at_path_start = False
    paren_depth = 0

    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    for tok in tokens:
        ttype = tok.type
        tstring = tok.string
        if ttype in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING):
            continue
        if ttype == tokenize.NEWLINE:
            if paren_depth == 0:
                state = "normal"
                at_path_start = False
            continue
        if ttype == tokenize.OP:
            if tstring in "([{":
                paren_depth += 1
            elif tstring in ")]}":
                paren_depth = max(0, paren_depth - 1)
            elif tstring == "," and state == "import_path":
                at_path_start = True
            continue
        if ttype == tokenize.NAME:
            if state == "normal" and tstring == "import":
                state = "import_path"
                at_path_start = True
                continue
            if state == "normal" and tstring == "from":
                state = "from_path"
                at_path_start = True
                continue
            if state == "from_path" and tstring == "import":
                state = "from_import"
                at_path_start = False
                continue
            if state in ("import_path", "from_path") and at_path_start and tstring == _OLD_PACKAGE_NAME:
                start = offsets[tok.start[0] - 1] + tok.start[1]
                end = offsets[tok.end[0] - 1] + tok.end[1]
                replacements.append((start, end, LIBREHARPER_PACKAGE_NAME))
            if state in ("import_path", "from_path"):
                at_path_start = False
            continue
        if ttype == tokenize.STRING:
            if not tstring or tstring[0] not in "'\"":
                continue
            try:
                value = ast.literal_eval(tstring)
            except (SyntaxError, ValueError):
                continue
            if isinstance(value, str) and _is_plugin_module_string(value):
                start = offsets[tok.start[0] - 1] + tok.start[1]
                end = offsets[tok.end[0] - 1] + tok.end[1]
                quote = tstring[0]
                replacements.append((start, end, quote + _rename_plugin_module_string(value) + quote))

    if not replacements:
        return source
    out = source
    for start, end, text in reversed(replacements):
        out = out[:start] + text + out[end:]
    return out


def _rewrite_python_file(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    rewritten = rewrite_plugin_package_source(source)
    if rewritten != source:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rewritten)


def _patch_staged_json_repair_import(package_dir: str) -> None:
    """Import vendored json_repair as this package's lib (see ``_keep_staged_lib_off_sys_path``)."""
    path = os.path.join(package_dir, "framework", "json_utils.py")
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    old = "        import json_repair\n"
    new = "        from %s.lib import json_repair\n" % LIBREHARPER_PACKAGE_NAME
    if old not in source:
        raise RuntimeError("LibreHarper json_utils.py is missing the json_repair import")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(source.replace(old, new, 1))


def _keep_staged_lib_off_sys_path(package_dir: str) -> None:
    """Do not put ``libreharper_plugin/lib`` on sys.path; LibrePy also ships a top-level json_repair."""
    path = os.path.join(package_dir, "framework", "uno_bootstrap.py")
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    old = '        (also_add_lib, ("%s", "lib")),\n' % LIBREHARPER_PACKAGE_NAME
    new = "        # Vendored json_repair is imported as %s.lib.json_repair.\n" % LIBREHARPER_PACKAGE_NAME
    if old not in source:
        raise RuntimeError("LibreHarper uno_bootstrap.py is missing the lib sys.path entry")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(source.replace(old, new, 1))


def _drop_staged_plugin_path_audit(package_dir: str) -> None:
    """The shared-name root audit has no role once LibreHarper owns its package."""
    init_path = os.path.join(package_dir, "__init__.py")
    with open(init_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(LIBREHARPER_PACKAGE_INIT)

    logging_path = os.path.join(package_dir, "framework", "logging.py")
    with open(logging_path, encoding="utf-8") as fh:
        source = fh.read()
    old = (
        "        try:\n"
        "            from %s import audit_plugin_roots\n"
        "\n"
        "            audit_plugin_roots()\n"
        "        except Exception:\n"
        '            log.exception("plugin path audit failed")\n'
    ) % LIBREHARPER_PACKAGE_NAME
    if old not in source:
        raise RuntimeError("LibreHarper logging.py is missing the plugin path audit call")
    with open(logging_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(source.replace(old, "", 1))


def _drop_staged_alias_importer(package_dir: str) -> None:
    """LibreHarper ships no writeragent alias; the host owns AliasImporter.

    ``register_alias_importer`` de-duplicates by class name, so a LibreHarper
    finder registered first would keep the host's importer off ``sys.meta_path``.
    """
    path = os.path.join(package_dir, "framework", "uno_bootstrap.py")
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    old = "    register_alias_importer()\n"
    if old not in source:
        raise RuntimeError("LibreHarper uno_bootstrap.py is missing the alias importer registration")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(source.replace(old, "", 1))


def relocate_libreharper_package(bundle_path: str) -> None:
    """Rename the staged ``plugin`` tree to ``libreharper_plugin`` and rewrite references."""
    plugin_dir = os.path.join(bundle_path, _OLD_PACKAGE_NAME)
    package_dir = os.path.join(bundle_path, LIBREHARPER_PACKAGE_NAME)
    if not os.path.isdir(plugin_dir):
        raise FileNotFoundError("LibreHarper bundle missing plugin/ before package rename")
    if os.path.exists(package_dir):
        raise FileExistsError("LibreHarper bundle already has %s/" % LIBREHARPER_PACKAGE_NAME)

    lib_dir = os.path.join(plugin_dir, "lib")
    for root, dirnames, filenames in os.walk(plugin_dir):
        if os.path.abspath(root) == os.path.abspath(plugin_dir):
            dirnames[:] = [name for name in dirnames if name != "lib"]
        elif os.path.abspath(root).startswith(os.path.abspath(lib_dir) + os.sep):
            continue
        for filename in filenames:
            if filename.endswith(".py"):
                _rewrite_python_file(os.path.join(root, filename))

    os.rename(plugin_dir, package_dir)

    lib_init = os.path.join(package_dir, "lib", "__init__.py")
    os.makedirs(os.path.dirname(lib_init), exist_ok=True)
    if not os.path.isfile(lib_init):
        with open(lib_init, "w", encoding="utf-8", newline="\n") as fh:
            fh.write('"""Vendored packages imported as %s.lib.*."""\n' % LIBREHARPER_PACKAGE_NAME)

    _patch_staged_json_repair_import(package_dir)
    _keep_staged_lib_off_sys_path(package_dir)
    _drop_staged_alias_importer(package_dir)
    _drop_staged_plugin_path_audit(package_dir)
