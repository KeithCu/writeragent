"""File selection for LibrePy OXT (Layers 0–6 only; no chat/MCP/embeddings trees)."""

from __future__ import annotations

import os

# Spreadsheet-import xl parity helpers — WriterAgent only for now; see
# docs/scripting/librepy-split.md (Explicit exclusions).
LIBREPY_CALC_FUNCTIONS_EXCLUDES: tuple[str, ...] = (
    "calc_functions.py",
    "venv/calc_functions.py",
    "venv/calc_functions_a_c.py",
    "venv/calc_functions_d_h.py",
    "venv/calc_functions_i_m.py",
    "venv/calc_functions_n_s.py",
    "venv/calc_functions_t_z.py",
    "venv/calc_functions_util.py",
)

# vendor/ package dirs copied into plugin/lib/ (WriterAgent ships full requirements-vendor.txt).
# Excluded from LibrePy: snowballstemmer (grammar/embeddings), websockets (CDP), defusedxml (embeddings).
LIBREPY_VENDOR_PACKAGES: frozenset[str] = frozenset(
    {"isodate", "json_repair", "latex2mathml", "mathml_to_latex"}
)

# Whole subtrees under plugin/, minus relative paths in the exclude set.
LIBREPY_PLUGIN_DIRS: dict[str, tuple[str, ...]] = {
    "plugin/scripting/": (
        *LIBREPY_CALC_FUNCTIONS_EXCLUDES,
        "duckdb_sql.py",
        "venv/duckdb_sql.py",
        # WriterAgent grammar engines; LibrePy leaves these domains dead if invoked.
        "venv/vale.py",
        "venv/languagetool.py",
        "venv/audio_recorder.py",
        "venv/audio_record_main.py",
        "audio_silence_detector.py",
        "audio_recorder_service.py",
        "writeragent_api.py",
        # Samples import `writeragent`, which LibrePy omits.
        "samples/",
    ),
    "plugin/vision/": ("vision_tools.py",),
    "plugin/contrib/scripting/assets/editor/": (),
    "plugin/contrib/nbformat/": (),
    "plugin/notebook/": (),
    # Excel Python-in-Excel → DAG =PY auto-convert on open and export on save (stdlib OOXML only).
    # The command-line converter (cli.py and the __main__.py that imports it) is WriterAgent-only for now.
    "plugin/calc/excel_py_convert/": ("cli.py", "__main__.py"),
}

# Explicit files outside the directory rules above.
LIBREPY_PLUGIN_FILES: tuple[str, ...] = (
    "plugin/__init__.py",
    "plugin/main_core.py",
    "plugin/menu_handlers.py",
    "plugin/bootstrap.py",
    "plugin/bootstrap_ui_hooks.py",
    "plugin/version.py",
    "plugin/librepy/__init__.py",
    "plugin/librepy/settings.py",
    "plugin/librepy/panel_factory.py",
    "plugin/librepy/python_sidebar.py",
    "plugin/librepy/sidebar_menus.py",
    "plugin/calc/__init__.py",
    "plugin/calc/addin_common.py",
    "plugin/calc/calc_addin_data.py",
    "plugin/calc/bridge.py",
    "plugin/calc/address_utils.py",
    "plugin/calc/calc_utils.py",
    "plugin/calc/manipulator.py",
    "plugin/calc/error_detector.py",
    "plugin/calc/formula_dep_chain.py",
    "plugin/calc/array_formula.py",
    "plugin/calc/formula_fill.py",
    "plugin/calc/formula_dialect.py",
    "plugin/calc/datetime_wire.py",
    "plugin/calc/inspector.py",
    "plugin/calc/analyzer.py",
    "plugin/calc/navigation.py",
    "plugin/calc/tabular_egress.py",
    "plugin/calc/rich_html.py",
    "plugin/calc/analysis_egress.py",
    "plugin/calc/quant_egress.py",
    "plugin/calc/vision_egress.py",
    "plugin/calc/python/__init__.py",
    "plugin/calc/python/addin_librepy.py",
    "plugin/calc/python/addin_impl.py",
    "plugin/calc/python/addin_values.py",
    "plugin/calc/python/spill.py",
    "plugin/calc/python/function.py",
    "plugin/calc/python/editor.py",
    "plugin/calc/python/cell_editor_ui.py",
    "plugin/calc/python/xl_static_rewrite.py",
    "plugin/calc/python/formula_edit.py",
    "plugin/calc/python/editor_context_menu.py",
    "plugin/calc/python/image_egress.py",
    "plugin/calc/python/formula_locator_cache.py",
    "plugin/calc/python/cell_discovery.py",
    "plugin/calc/python/geometric_recalc_core.py",
    "plugin/calc/python/geometric_recalc.py",
    "plugin/calc/python/sheet_modify.py",
    "plugin/calc/python/collabora_formula.py",
    "plugin/calc/python/diagnostics.py",
    "plugin/calc/python/init_script_editor.py",
    "plugin/calc/python/workbook_lifecycle.py",
    "plugin/calc/python/workbook_state.py",
    "plugin/doc/__init__.py",
    "plugin/doc/text_helpers.py",
    "plugin/doc/udprops.py",
    "plugin/doc/visual_helpers.py",
    "plugin/doc/compound_undo.py",
    "plugin/doc/temp_files.py",
    "plugin/writer/html_export.py",
    "plugin/writer/html_import.py",
    "plugin/writer/html_insert.py",
    "plugin/writer/html_block_replace.py",
    "plugin/writer/host_para_props.py",
    "plugin/writer/html_import_prep.py",
    "plugin/writer/edit_locks.py",
    "plugin/writer/bookmark_restore.py",
    "plugin/writer/nbsp_normalize.py",
    "plugin/writer/html_import_styles.py",
    "plugin/writer/write_report.py",
    "plugin/writer/hyperlink_fixup.py",
    "plugin/writer/image_placeholders.py",
    "plugin/writer/record_changes.py",
    "plugin/writer/field_restore.py",
    "plugin/writer/word_diff_split.py",
    "plugin/writer/html_ruby.py",
    "plugin/writer/range_copy.py",
    "plugin/writer/table_nesting.py",
    "plugin/writer/xhtml_style_postprocess.py",
    "plugin/writer/page_png.py",
    "plugin/writer/math/__init__.py",
    "plugin/writer/math/latex_dialog.py",
    "plugin/writer/math/math_mml_convert.py",
    "plugin/writer/math/math_mml_export.py",
    "plugin/writer/math/html_math_segment.py",
    "plugin/writer/images/__init__.py",
    "plugin/writer/images/image_tools.py",  # graphic insert; image_utils.py is LLM gen (WriterAgent only)
    "plugin/chatbot/bug_report.py",
    "plugin/chatbot/dialogs.py",
    "plugin/chatbot/extension_update_check.py",
    "plugin/chatbot/module_config_dialog.py",
    "plugin/chatbot/settings_fields.py",
    "plugin/framework/__init__.py",
    "plugin/framework/ast_stmt_edit.py",
    "plugin/framework/color.py",
    "plugin/framework/config.py",
    "plugin/framework/config_schema.py",
    "plugin/framework/keystore.py",
    "plugin/framework/constants.py",
    "plugin/framework/deal_shim.py",
    "plugin/framework/doc_type.py",
    "plugin/framework/ipc.py",
    "plugin/framework/subprocess_env.py",
    "plugin/framework/html_stripper.py",
    "plugin/framework/errors.py",
    "plugin/framework/json_utils.py",
    "plugin/framework/i18n.py",
    "plugin/framework/event_bus.py",
    "plugin/framework/gc_policy.py",
    "plugin/framework/service.py",
    "plugin/framework/url_utils.py",
    "plugin/framework/thread_guard.py",
    "plugin/framework/uno_bootstrap.py",
    "plugin/framework/main_shared.py",
    "plugin/framework/log_redaction.py",
    "plugin/framework/logging.py",
    "plugin/framework/process_global.py",
    "plugin/framework/uno_context.py",
    "plugin/framework/scratch_writer.py",
    "plugin/framework/vcl_pumping.py",
    "plugin/framework/worker_pool.py",
    "plugin/framework/managed_subprocess.py",
    "plugin/framework/appearance.py",
    "plugin/framework/menu_icon_dpi.py",
    "plugin/framework/async_drain_guard.py",
    "plugin/framework/async_stream.py",
    "plugin/framework/stream_batch.py",
    "plugin/framework/stream_delta.py",
    "plugin/framework/blocking_wait.py",
    "plugin/framework/child_runtime.py",
    "plugin/framework/warm_child.py",
    "plugin/framework/sidebar_column.py",
    "plugin/framework/queue_executor.py",
    "plugin/framework/dev_build.py",
    "plugin/framework/send_cancellation.py",
    "plugin/framework/llm_lanes.py",
    "plugin/framework/uno_listeners.py",
    "plugin/framework/module_base.py",
    "plugin/framework/module_graph.py",
    "plugin/framework/ast_stmt_edit.py",
    "plugin/framework/client/__init__.py",
    "plugin/framework/client/errors.py",
    # errors.py does ``from .responses_shim import responses_failed_message``.
    "plugin/framework/client/responses_shim.py",
    # responses_shim.py imports its pure helpers from shim_helpers.py.
    "plugin/framework/client/shim_helpers.py",
    "plugin/framework/client/requests.py",
    # sync_request is a URL adapter over LlmHttpTransport (stop, timeout, retry, redaction).
    "plugin/framework/client/http_transport.py",
    # http_transport.py does from . import http_security, and requests.py imports origin_and_path from it.
    "plugin/framework/client/http_security.py",
    # requests.py calls LocalHttpsCertificateFallback for local HTTPS retries.
    "plugin/framework/client/request_controls.py",
    "plugin/framework/client/ssl_helpers.py",
    "plugin/framework/client/provider_detection.py",
    "plugin/scripting/sandbox_cache.py",
    "plugin/contrib/__init__.py",
    "plugin/contrib/smolagents/__init__.py",
    "plugin/contrib/smolagents/local_python_executor.py",
    "plugin/contrib/smolagents/utils.py",
    "plugin/contrib/vec_pack/__init__.py",
)

LIBREPY_SMOLAGENTS_EXCLUDE = frozenset(
    {
        "agents.py",
        "models.py",
        "memory.py",
        "default_tools.py",
        "remote_executors.py",
        "cli.py",
        "monitoring.py",
        "gradio_ui.py",
        "prompts",
        "vision",
        # Tool type is unused at runtime in local_python_executor (dict only).
        "tools.py",
        "agent_types.py",
        "tool_validation.py",
        "_function_type_hints_utils.py",
    }
)

# Venv worker imports local_python_executor only; full __init__.py star-imports excluded modules.
LIBREPY_SMOLAGENTS_INIT = '''\
"""Slim smolagents package init for LibrePy (venv worker needs local_python_executor only)."""

__version__ = "1.25.0.dev0"
'''


def slim_librepy_smolagents_init(bundle_plugin_dir: str) -> None:
    """Replace vendored smolagents __init__.py so excluded modules are not imported."""
    init_path = os.path.join(bundle_plugin_dir, "contrib", "smolagents", "__init__.py")
    if not os.path.isfile(init_path):
        raise FileNotFoundError("LibrePy bundle missing smolagents __init__: %s" % init_path)
    with open(init_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(LIBREPY_SMOLAGENTS_INIT)


def iter_librepy_vendor_packages(vendor_dir: str) -> list[str]:
    """Return vendor/ top-level package directory names to copy into LibrePy plugin/lib/."""
    if not os.path.isdir(vendor_dir):
        return []
    found: list[str] = []
    for entry in sorted(os.listdir(vendor_dir)):
        if entry.endswith(".dist-info") or entry.startswith(("_", ".")):
            continue
        src_path = os.path.join(vendor_dir, entry)
        if not os.path.isdir(src_path):
            continue
        if entry in LIBREPY_VENDOR_PACKAGES:
            found.append(entry)
    missing = sorted(LIBREPY_VENDOR_PACKAGES - set(found))
    if missing:
        raise FileNotFoundError(
            "LibrePy vendor missing required packages under %s: %s (run: make vendor)"
            % (vendor_dir, ", ".join(missing))
        )
    return found


def _norm(path: str) -> str:
    return path.replace(os.sep, "/")


def _is_excluded(rel: str, excludes: tuple[str, ...]) -> bool:
    rel = _norm(rel)
    for pat in excludes:
        pat = _norm(pat)
        if pat.endswith("/"):
            if rel.startswith(pat) or ("/" + pat) in rel:
                return True
        elif rel == pat or rel.endswith("/" + pat):
            return True
    return False


def collect_librepy_plugin_paths(base_dir: str) -> list[str]:
    """Return project-relative plugin paths to copy into the LibrePy bundle."""
    found: set[str] = set()

    for rel in LIBREPY_PLUGIN_FILES:
        full = os.path.join(base_dir, rel)
        if os.path.isfile(full):
            found.add(_norm(rel))

    for dir_rel, excludes in LIBREPY_PLUGIN_DIRS.items():
        full_dir = os.path.join(base_dir, dir_rel)
        if not os.path.isdir(full_dir):
            continue
        for root, dirnames, filenames in os.walk(full_dir):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for fn in filenames:
                if fn.endswith((".pyc", ".pyo")):
                    continue
                filepath = os.path.join(root, fn)
                rel = _norm(os.path.relpath(filepath, base_dir))
                if _is_excluded(os.path.relpath(filepath, full_dir), excludes):
                    continue
                if rel.startswith("plugin/contrib/smolagents/"):
                    name = os.path.basename(rel)
                    if name in LIBREPY_SMOLAGENTS_EXCLUDE:
                        continue
                found.add(rel)

    missing = [p for p in LIBREPY_PLUGIN_FILES if p not in found]
    if missing:
        raise FileNotFoundError("LibrePy bundle missing required plugin files: %s" % ", ".join(missing))

    return sorted(found)
