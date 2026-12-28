# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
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
from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any, cast

import uno
from com.sun.star.awt import XItemListener, XTextListener

if TYPE_CHECKING:
    from collections.abc import Callable
    from com.sun.star.awt import ItemEvent, TextEvent

from plugin import _manifest
from plugin.chatbot.bug_report import open_url_in_browser
from plugin.chatbot import settings_tab_order
from plugin.framework.errors import ConfigValidationError, UnoObjectError, best_effort, suppress_disposed
from plugin.framework.menu_icon_dpi import menu_icon_asset_url, pick_shipped_icon, resolve_menu_icon_pixel_size
from plugin.framework.uno_context import get_extension_url
from plugin.framework.i18n import N_, _
from plugin.framework import keystore
from plugin.framework.config import (
    api_key_field_text,
    api_key_needs_keystore_read,
    api_key_slot_value,
    cached_api_key_for_endpoint,
    get_api_key_for_endpoint,
    get_config,
    get_current_endpoint,
    get_secret_config,
    get_stored_grammar_model,
    save,
    secret_config_field_text,
)
from plugin.framework.client.model_fetcher import (
    ENDPOINT_PRESETS,
    cached_image_models,
    cached_stt_models,
    cached_text_models,
    cached_tts_models,
    clear_settings_catalog_cache,
    drop_non_text_models,
    endpoint_url_suitable_for_v1_models_fetch,
    fetch_available_image_models,
    fetch_available_models,
    fetch_available_stt_models,
    fetch_available_tts_models,
    get_image_model,
    get_stt_model,
    get_text_model,
    get_tts_model,
    set_text_model,
    settings_catalog_is_warm,
    fetch_together_tts_voices,
)
from plugin.framework.client.provider_detection import get_provider_from_endpoint
from plugin.framework.url_utils import normalize_endpoint_url
from plugin.framework.model_lru import is_model_combobox_placeholder, lru_config_key, sanitize_model_combobox_value
from plugin.framework.queue_executor import main
from plugin.framework.worker_pool import run_in_background
from plugin.framework.config_schema import get_config_schema
from plugin.chatbot.settings_fields import populate_settings_control, read_secret_in_background, read_settings_control, secret_location_label, stored_select_value
from plugin.framework.logging import init_logging
from plugin.chatbot.config_ui_helpers import (
    endpoint_from_selector_text,
    override_has_key,
    populate_combobox_with_lru,
    populate_image_model_selector,
    populate_endpoint_selector,
)
from plugin.chatbot.history_db import HAS_SQLITE
from plugin.scripting.venv_probe_ui import ScriptingVenvTestListener, VenvProbeProgressDialog

from plugin.framework.uno_listeners import BaseActionListener, BaseListener, BaseTopWindowListener
from .dialogs import (
    TabListener, close_modeless_dialog, is_checkbox_control, get_checkbox_state,
    get_optional, set_control_enabled, set_control_text, get_control_text,
    load_writeragent_dialog, msgbox,
)

log = logging.getLogger(__name__)

# com.sun.star.awt.ImagePosition.LeftCenter
_IMAGE_POSITION_LEFT_CENTER = 1

_MODEL_LRU_KEYS: dict[str, str] = {
    "text_model": "model_lru",
    "audio__stt_model": "audio_model_lru",
    "audio__tts_model": "tts_model_lru",
}


# Compact starter buttons: 16 on 1× and macOS (see menu_icon_dpi.resolve_menu_icon_pixel_size);
# HiDPI keeps 48 (UnoControlButton does not scale ImageURL) and mid scales use 32.
# Do not use dialog getPosSize — AppFont before execute would pick tiny icons on HiDPI (see provider_logos.NOTICE).
_PROVIDER_ICON_PX = (16, 32, 48)
# menu_icon_dpi returns 16/24/32/40 (always 16 on macOS); map so ~2× still gets the 48 mark that looked good.
_MENU_PX_TO_PROVIDER = {16: 16, 24: 32, 32: 48, 40: 48}


def provider_icon_filename(stem: str, ctx: Any = None, px: int | None = None) -> str:
    """Asset basename under extension/assets/ (openrouter_16.png / _32 / _48).

    Picks a shipped size from VCL DPI so 1× buttons are not clipped by a 48px
    mark, while HiDPI keeps the large mark (macOS always resolves 16; see
    menu_icon_dpi.resolve_menu_icon_pixel_size). Probe miss prefers HiDPI large.
    """
    if px is None:
        menu_px = resolve_menu_icon_pixel_size(ctx)
        px = _MENU_PX_TO_PROVIDER.get(int(menu_px), 48)
    return pick_shipped_icon(stem, int(px), _PROVIDER_ICON_PX, fallback_px=48)


def apply_provider_button_icon(ctrl: Any, ctx: Any, stem: str) -> None:
    """Load the mark onto a PushButton control model aligned with LeftCenter."""
    filename = provider_icon_filename(stem, ctx=ctx)
    ext_url = get_extension_url(ctx)
    if not ext_url:
        return
    model = ctrl.getModel()
    model.ImageURL = menu_icon_asset_url(ext_url, filename)
    model.ImagePosition = _IMAGE_POSITION_LEFT_CENTER


# ── Generic Helpers ──────────────────────────────────────────────────

def input_box(ctx: Any, message: str, title: str = "", default: str = "") -> tuple[str, str]:
    """Shows input dialog (EditInputDialog.xdl). Returns (result_text, extra_prompt) if OK, else ("", "")."""
    init_logging(ctx)
    log.debug("input_box: opening Edit Input dialog")
    # Same loader as the other XDL dialogs: this ctx, then DialogProvider2
    # when DialogProvider cannot create the window. None is a failed load;
    # the loader already logged the provider errors.
    dlg = load_writeragent_dialog("EditInputDialog", ctx)
    if dlg is None:
        log.error("input_box: failed to create dialog")
        raise UnoObjectError("Failed to create dialog: EditInputDialog")

    need_dispose = True
    try:
        dlg.getControl("label").getModel().Label = str(message)
        set_control_text(dlg.getControl("edit"), str(default))
        if title:
            dlg.getModel().Title = title

        prompt_ctrl = dlg.getControl("prompt_selector")
        current_prompt = get_config("additional_instructions")
        populate_combobox_with_lru(prompt_ctrl, current_prompt, "prompt_lru", "")

        model_selector = get_optional(dlg, "model_selector")
        if model_selector:
            current_endpoint = get_current_endpoint()
            current_model = get_text_model()
            # Fill from LRU plus provider defaults. A catalog HTTP on this
            # thread blocks LibreOffice for the full timeout on a slow or
            # dead endpoint.
            populate_combobox_with_lru(
                model_selector, current_model, "model_lru", current_endpoint,
            )

        token_controls = (
            (get_optional(dlg, "extend_max_tokens"), "chatbot.extend_selection_max_tokens"),
            (get_optional(dlg, "edit_extra_tokens"), "chatbot.edit_selection_max_new_tokens"),
        )
        for ctrl, cfg_key in token_controls:
            if ctrl:
                set_control_text(ctrl, str(get_config(cfg_key)))

        dlg.getControl("edit").setFocus()
        dlg.getControl("edit").setSelection(uno.createUnoStruct("com.sun.star.awt.Selection", 0, len(str(default))))

        if dlg.execute():
            ret_text = get_control_text(dlg.getControl("edit"))
            ret_prompt = prompt_ctrl.getText()
            if model_selector:
                chosen = model_selector.getText()
                if chosen:
                    set_text_model(chosen, update_lru=True)
            values = {
                cfg_key: get_control_text(ctrl)
                for ctrl, cfg_key in token_controls
                if ctrl
            }
            if values:
                save(values)
            return ret_text, ret_prompt
        # ESC/close: execute() returned false — skip dispose in finally (double dispose segfaults LO).
        need_dispose = False
        return "", ""
    except Exception as e:
        log.exception("input_box failed")
        raise UnoObjectError(f"Error in input_box: {e}") from e
    finally:
        if need_dispose:
            dlg.dispose()


class SettingsDialog:
    """Manages the lifecycle of the WriterAgent Settings dialog."""

    _ctx: Any
    _dlg: Any
    _endpoint_listener: Any
    _mcp_servers: Any
    _tts_test_listener: TtsTestVoiceListener | None
    _attached: list[tuple[Any, str, Any]]
    _closed: bool

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._dlg = None
        self._endpoint_listener = None
        self._mcp_servers = None
        self._tts_test_listener = None
        self._attached = []
        self._closed = False

    def _attach(self, ctrl: Any, kind: str, listener: Any) -> None:
        getattr(ctrl, f"add{kind}Listener")(listener)
        self._attached.append((ctrl, f"remove{kind}Listener", listener))

    def _attach_combo(self, ctrl: Any, listener: Any) -> None:
        self._attach(ctrl, "Item", listener)
        self._attach(ctrl, "Text", listener)

    def show(self) -> dict[str, Any]:
        """Execute the settings dialog and apply results.

        Returns the applied result dict, or {} when the user cancelled or the dialog failed.
        """
        # Lazy: cycle (settings_dialog imports dialog_views).
        from .settings_dialog import get_settings_field_specs, apply_settings_result

        log.debug("SettingsDialog.show entry")
        init_logging(self._ctx)

        try:
            self._create_dialog()
            set_active_settings_dialog(self._dlg)

            field_specs = get_settings_field_specs(self._ctx)
            current_endpoint = get_current_endpoint()

            self._setup_tabs()
            self._populate_fields(field_specs, current_endpoint)
            from plugin.mcp_client.settings_ui import McpServersEditor

            self._mcp_servers = McpServersEditor.attach(self._dlg, self._attach)
            test_conn_btn = get_optional(self._dlg, "btn_test_conn")
            if test_conn_btn:
                test_conn_btn.addActionListener(
                    TestConnectionListener(self._ctx, self._dlg, self._endpoint_listener)
                )
            self._start_secret_reads(field_specs, current_endpoint)
            self._schedule_initial_models_fetch(current_endpoint)
            self._apply_sqlite_restrictions()

            self._dlg.getModel().Title = _("Settings")

            self._dlg.getControl("endpoint").setFocus()

            while self._dlg.execute():
                result = self._extract_results(field_specs)
                if not result:
                    break
                try:
                    apply_settings_result(
                        self._ctx,
                        result,
                        field_specs,
                        grammar_endpoint=(
                            self._endpoint_listener.grammar_painted_endpoint
                            if self._endpoint_listener
                            else None
                        ),
                    )
                    # init_logging runs on save so log level changes apply without restart.
                    init_logging(self._ctx)
                    # Save external MCP servers and adopt connections a Settings probe just listed unchanged.
                    from plugin.mcp_client.client import drop_connections

                    drop_connections(adopt=self._mcp_servers.save() if self._mcp_servers else ())
                    return result
                except ConfigValidationError as ve:
                    msgbox(self._ctx, _("Invalid Setting"), str(ve))
            return {}
        except Exception as e:
            log.exception("Failed to open Settings")
            msgbox(self._ctx, _("Error"), _("Failed to open Settings: {0}").format(e))
            return {}
        finally:
            self._cleanup()

    def _start_secret_reads(self, field_specs: list[dict[str, Any]], current_endpoint: str) -> None:
        if self._endpoint_listener:
            self._endpoint_listener.start_key_read(current_endpoint)
        for spec in field_specs:
            config_key = spec.get("config_key")
            val = str(spec.get("value") or "")
            if not config_key or not keystore.is_ref(val):
                continue
            ctrl = get_optional(self._dlg, spec["name"])
            if ctrl is None:
                continue
            self._start_config_secret_read(ctrl, val, str(config_key))

    def _start_config_secret_read(self, ctrl: Any, ref: str, config_key: str) -> None:
        read_secret_in_background(
            ctrl,
            ref,
            read=lambda: get_secret_config(config_key),
            on_done=lambda: set_control_text(ctrl, secret_config_field_text(config_key)),
            is_closed=lambda: self._closed,
        )

    def _create_dialog(self) -> None:
        # Loader returns None after DialogProvider and DialogProvider2 both fail.
        # show() only message-boxes exceptions, so a silent None would close with no dialog.
        self._dlg = load_writeragent_dialog("SettingsDialog", self._ctx)
        if self._dlg is None:
            raise UnoObjectError("Failed to create dialog: SettingsDialog")

    def _setup_tabs(self) -> None:
        self._dlg.getControl("btn_tab_chat").addActionListener(TabListener(self._dlg, 1))
        self._dlg.getControl("btn_tab_image").addActionListener(TabListener(self._dlg, 2))

        edit_config_btn = get_optional(self._dlg, "btn_edit_config_json")
        if edit_config_btn:
            edit_config_btn.addActionListener(EditConfigListener(self._ctx))

        # Starter button endpoint URLs come from ENDPOINT_PRESETS so the buttons
        # and the endpoint combobox share one URL table.
        preset_urls = dict(ENDPOINT_PRESETS)
        starters = (
            ("btn_openrouter", "openrouter", "OpenRouter", "https://openrouter.ai/keys"),
            ("btn_together", "together", "Together AI", "https://api.together.ai/settings/api-keys"),
            ("btn_hf", "huggingface", "Hugging Face", "https://huggingface.co/settings/tokens"),
            ("btn_nvidia", "nvidia", "NVIDIA NIM", "https://build.nvidia.com/settings/api-keys"),
        )
        for btn_id, stem, preset_label, signup_url in starters:
            btn = get_optional(self._dlg, btn_id)
            if not btn:
                continue
            starter = ProviderStarterListener(
                self._ctx,
                self._dlg,
                preset_urls[preset_label],
                signup_url,
                get_listener=lambda: self._endpoint_listener,
            )
            btn.addActionListener(starter)
            apply_provider_button_icon(btn, self._ctx, stem)

        setup_module_tabs(self._dlg)
        action_buttons = (
            ("scripting__test_venv", lambda: ScriptingVenvTestListener(self._ctx, self._dlg)),
            ("scripting__test_ppt_master_data", lambda: PptMasterDataTestListener(self._ctx, self._dlg)),
            ("scripting__download_audio_binaries", lambda: DownloadAudioListener(self._ctx, self._dlg)),
            ("mcp__copy_config", lambda: CopyMcpConfigListener(self._ctx, self._dlg)),
            ("mcp__test_tunnel", lambda: TestTunnelListener(self._ctx, self._dlg)),
            ("doc__grammar_proofreader_recheck", lambda: RecheckGrammarListener(self._ctx)),
        )
        for btn_name, factory in action_buttons:
            btn = get_optional(self._dlg, btn_name)
            if btn:
                self._attach(btn, "Action", factory())

        port_ctrl = get_optional(self._dlg, "mcp__mcp_port")
        if port_ctrl:
            self._attach(port_ctrl, "Text", McpSnippetListener(self._dlg))

        tunnel_enabled_ctrl = get_optional(self._dlg, "mcp__tunnel_enabled")
        if tunnel_enabled_ctrl:
            self._attach(tunnel_enabled_ctrl, "Item", McpSnippetListener(self._dlg))

        provider_ctrl = get_optional(self._dlg, "mcp__tunnel_provider")
        if provider_ctrl:
            self._attach_combo(provider_ctrl, McpSnippetListener(self._dlg))

    def _populate_fields(self, field_specs: list[dict[str, Any]], current_endpoint: str) -> None:
        raw_api_key = next((str(f.get("value") or "") for f in field_specs if f.get("name") == "api_key"), "")
        if keystore.is_ref(raw_api_key):
            api_key_val: str | None = None if api_key_needs_keystore_read(current_endpoint) else ""
        else:
            api_key_val = raw_api_key

        for field in field_specs:
            name = field["name"]
            # get_optional returns None for a name missing from the XDL
            # (and still raises if the dialog is disposed). getControl
            # raises on a missing name and aborts show() before execute().
            ctrl = get_optional(self._dlg, name)
            if ctrl is None:
                log.warning("Settings dialog missing control %r", name)
                continue

            val = field["value"]

            if name in _MODEL_LRU_KEYS:
                # LRU plus defaults only. This fill runs before execute();
                # a catalog fetch here freezes LibreOffice for the timeout.
                # _schedule_initial_models_fetch loads it on the debounced worker.
                populate_combobox_with_lru(
                    ctrl, val, _MODEL_LRU_KEYS[name], current_endpoint,
                    api_key_override=api_key_val,
                )
            elif name == "image_model":
                populate_image_model_selector(
                    ctrl, override_endpoint=current_endpoint,
                    api_key_override=api_key_val,
                )
            elif name == "additional_instructions":
                populate_combobox_with_lru(ctrl, val, "prompt_lru", "")
            elif name == "endpoint":
                populate_endpoint_selector(ctrl, val)
                self._setup_endpoint_listener(ctrl)
            elif name == "image_base_size":
                populate_combobox_with_lru(ctrl, val, "image_base_size_lru", "")
            elif name == "doc__grammar_proofreader_model":
                populate_combobox_with_lru(
                    ctrl, val, "model_lru", current_endpoint,
                    api_key_override=api_key_val, keep_blank=True,
                )
            else:
                populate_settings_control(ctrl, field)

        # Populate non-persisted client config snippet
        sync_mcp_config_snippet(self._dlg)
        self._setup_audio_listeners()
        backend_ctrl = get_optional(self._dlg, "agent_backend__backend_id")
        if backend_ctrl:
            self._attach_combo(backend_ctrl, _SyncComboListener(self._dlg, sync_acp_model_ui))
            sync_acp_model_ui(self._dlg)

    def _setup_audio_listeners(self) -> None:
        test_btn = get_optional(self._dlg, "audio__test_voice")
        if test_btn:
            self._tts_test_listener = TtsTestVoiceListener(self._ctx, self._dlg)
            self._attach(test_btn, "Action", self._tts_test_listener)

        for names, sync_fn in (
            (("audio__tts_provider", "audio__tts_model"), sync_tts_ui),
            (("audio__stt_provider",), sync_stt_ui),
        ):
            ctrls = [c for name in names if (c := get_optional(self._dlg, name))]
            if ctrls:
                listener = _SyncComboListener(self._dlg, sync_fn)
                for ctrl in ctrls:
                    self._attach_combo(ctrl, listener)
                sync_fn(self._dlg)

    def _schedule_initial_models_fetch(self, endpoint: str) -> None:
        """Fetch the catalog off the UI thread for every provider; the combos already show the LRU."""
        from plugin.framework.client.auth import provider_requires_api_key

        listener = self._endpoint_listener
        if not listener or not endpoint or api_key_needs_keystore_read(endpoint):
            return
        provider = get_provider_from_endpoint(endpoint)
        # A key-gated host with an empty key cannot list models. Local and
        # custom endpoints do not use that gate.
        if provider and provider_requires_api_key(provider):
            if not str(cached_api_key_for_endpoint(endpoint) or "").strip():
                return
        listener._schedule_debounced_models_fetch()

    def _setup_endpoint_listener(self, ctrl: Any) -> None:
        self._endpoint_listener = EndpointCombinedListener(self._dlg, self._ctx, ctrl)
        self._attach_combo(ctrl, self._endpoint_listener)

        ak_ctrl = get_optional(self._dlg, "api_key")
        if ak_ctrl:
            self._attach(ak_ctrl, "Text", ApiKeyTextListener(self._endpoint_listener))

    def _apply_sqlite_restrictions(self) -> None:
        if not HAS_SQLITE:
            for name in (
                "chatbot__web_cache_max_mb",
                "chatbot__web_cache_validity_days",
                "chatbot__web_research_cache_enabled",
            ):
                ctrl = get_optional(self._dlg, name)
                if ctrl:
                    set_control_enabled(ctrl, False)

    def _extract_results(self, field_specs: list[dict[str, Any]]) -> dict[str, Any]:
        # Mixed checkbox bools and text strings; without this mypy infers dict[str, str]
        # from the empty-control "" default once SettingsDialog has class-body annotations.
        result: dict[str, Any] = {}
        for field in field_specs:
            name = field["name"]
            # Missing controls skip via get_optional; one unknown id must not abort the whole extract.
            ctrl = get_optional(self._dlg, name)
            if ctrl is None:
                continue

            try:
                value = read_settings_control(ctrl, field)
            except Exception:
                log.exception("Failed to extract field %s", name)
                continue
            if value is None:
                continue
            result[name] = value
        return result

    def _cleanup(self) -> None:
        self._closed = True
        # suppress_disposed in finally so teardown errors do not mask the original show() failure.
        if self._endpoint_listener:
            with suppress_disposed("close endpoint listener", logger=log, suppress_all=False):
                self._endpoint_listener.close()
        if self._tts_test_listener:
            with suppress_disposed("close tts test progress", logger=log, suppress_all=False):
                self._tts_test_listener.close()
        if self._mcp_servers:
            with suppress_disposed("close mcp servers editor", logger=log, suppress_all=False):
                self._mcp_servers.close()
        if self._dlg is not None:
            for ctrl, method, listener in self._attached:
                with suppress_disposed("detach settings listener", logger=log, suppress_all=False):
                    getattr(ctrl, method)(listener)
        clear_active_settings_dialog(self._dlg)
        if self._dlg is not None:
            with suppress_disposed("dispose settings dialog", logger=log, suppress_all=False):
                self._dlg.dispose()


def settings_box(ctx: Any) -> dict[str, Any]:
    """Entry point for settings dialog."""
    return SettingsDialog(ctx).show()


# ── Listeners ────────────────────────────────────────────────────────


class EditConfigListener(BaseActionListener):
    _ctx: Any

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
    def on_action_performed(self, rEvent: Any) -> None:
        from .external_editor import open_writeragent_json_in_editor
        open_writeragent_json_in_editor(self._ctx)


class RecheckGrammarListener(BaseActionListener):
    """Doc tab: dump this document's grammar L2 plus all of L1, then PROOFREAD_AGAIN."""

    _ctx: Any

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    def on_action_performed(self, rEvent: Any) -> None:
        del rEvent
        from plugin.writer.locale.grammar_proofread_cache import recheck_active_document_grammar

        recheck_active_document_grammar(self._ctx)


class ProviderStarterListener(BaseActionListener):
    """When a provider starter button is clicked, select its endpoint, sync key, and open signup page."""

    _ctx: Any
    _dlg: Any
    _endpoint_url: str
    _signup_url: str
    _get_listener: Callable[[], Any]

    def __init__(
        self,
        ctx: Any,
        dlg: Any,
        endpoint_url: str,
        signup_url: str,
        get_listener: Callable[[], Any],
    ) -> None:
        self._ctx = ctx
        self._dlg = dlg
        self._endpoint_url = endpoint_url
        self._signup_url = signup_url
        self._get_listener = get_listener

    def on_action_performed(self, rEvent: Any) -> None:
        endpoint_ctrl = get_optional(self._dlg, "endpoint")
        if endpoint_ctrl:
            set_control_text(endpoint_ctrl, self._endpoint_url)
            listener = self._get_listener()
            if listener is not None:
                listener._sync_api_key(force=True)
            ak_ctrl = get_optional(self._dlg, "api_key")
            if ak_ctrl:
                ak_ctrl.setFocus()
        open_url_in_browser(self._ctx, self._signup_url)


class TestConnectionListener(BaseActionListener):
    _ctx: Any
    _dlg: Any
    _endpoint_listener: Any

    def __init__(self, ctx: Any, dlg: Any, endpoint_listener: Any = None) -> None:
        self._ctx = ctx
        self._dlg = dlg
        self._endpoint_listener = endpoint_listener

    def on_action_performed(self, rEvent: Any) -> None:
        from plugin.chatbot.quick_setup import check_endpoint_connection

        btn_test = get_optional(self._dlg, "btn_test_conn")
        lbl_status = get_optional(self._dlg, "lbl_test_status")
        if btn_test:
            set_control_enabled(btn_test, False)
        if lbl_status:
            set_control_text(lbl_status, _("Testing connection..."))
        # UI thread: reads the endpoint controls, then the catalog GET runs
        # on the settings worker. Do not wait for the connection probe.
        listener = self._endpoint_listener
        ak_ctrl = get_optional(self._dlg, "api_key")
        has_ref = ak_ctrl is not None and keystore.is_ref(get_control_text(ak_ctrl))
        if listener is not None:
            listener.force_catalog_refresh()
            api_key = "" if has_ref else (listener._api_key_override() or "")
        else:
            api_key = ""

        endpoint_ctrl = get_optional(self._dlg, "endpoint")
        endpoint_text = get_control_text(endpoint_ctrl) if endpoint_ctrl else ""
        endpoint = endpoint_from_selector_text(endpoint_text)

        def _worker() -> None:
            resolved_key = get_api_key_for_endpoint(endpoint) if has_ref else api_key
            msg = check_endpoint_connection(endpoint, resolved_key)[1]

            def _apply() -> None:
                if btn_test:
                    set_control_enabled(btn_test, True)
                if lbl_status:
                    set_control_text(lbl_status, msg)

            main.post(_apply)

        run_in_background(_worker, name="settings-test-conn", dedicated=True)


class _CtxDlgActionListener(BaseActionListener):
    _ctx: Any
    _dlg: Any

    def __init__(self, ctx: Any, dlg: Any) -> None:
        self._ctx = ctx
        self._dlg = dlg


class PptMasterDataTestListener(_CtxDlgActionListener):
    """Settings → Python: verify ppt-master skill tree at the path in the text field (saved or not)."""

    def on_action_performed(self, rEvent: Any) -> None:
        from plugin.ppt_master.paths import probe_data_path_with_progress

        path_ctrl = get_optional(self._dlg, "scripting__ppt_master_data_path")
        raw = get_control_text(path_ctrl) if path_ctrl else ""

        def probe(on_display: Callable[[str], None], on_status: Callable[[str], None] | None) -> Any:
            return probe_data_path_with_progress(raw, on_display, on_status=on_status)

        VenvProbeProgressDialog(self._ctx, parent_dlg=self._dlg).run_modal_probe(
            probe,
            title=N_("PPT-Master"),
        )


def _dialog_endpoint_url(dlg: Any) -> str | None:
    """Endpoint URL from the Settings combo, or None when that control is absent.

    None lets voice lookup use the saved endpoint. A present control is what
    the Speech model list was just filled from, including an unsaved preset.
    """
    ctrl = get_optional(dlg, "endpoint")
    if ctrl is None:
        return None
    return endpoint_from_selector_text(get_control_text(ctrl))


def _apply_stt_model_visibility(dlg: Any, provider_text: str) -> None:
    """Enable Audio Model for endpoint STT and Local Model for faster-whisper.

    Do not call ``XWindow.setVisible`` on these controls. Settings is one
    dialog with steps (General is step 1, Image is step 2, Speech is later).
    Audio Model is on the Speech step at the same Y as API Key. Each
    ``SettingsDialog.show`` builds a new dialog: ``createDialog`` already has
    a peer, then this sync runs, then ``execute()`` shows General. The first
    show never goes through ``TabListener``. ``setVisible(True)`` in that
    window paints the control on the current step and leaves its own Step
    unchanged, so every new dialog stacks "Audio Model:" on "API Key:".
    Closing and reopening builds another dialog and does it again. Assigning
    Step to 1 while already on General does not re-filter. Tab buttons only
    assign Step; they do not refresh STT visibility. Image then General does
    re-filter and hides the stray control. ``setEnable`` does not paint
    across steps; TTS Model already uses it for the same reason.
    """
    from plugin.audio.stt_service import stt_controls_enabled

    endpoint_on, local_on = stt_controls_enabled(provider_text)
    groups = (
        (endpoint_on, ("audio__stt_model", "label_audio__stt_model")),
        (local_on, ("audio__stt_local_model", "label_audio__stt_local_model")),
    )
    for enabled, names in groups:
        for name in names:
            ctrl = get_optional(dlg, name)
            if ctrl is None:
                continue
            set_control_enabled(ctrl, enabled)


def sync_stt_ui(dlg: Any) -> None:
    def _sync() -> None:
        prov_ctrl = get_optional(dlg, "audio__stt_provider")
        raw = str(prov_ctrl.getText() or "") if prov_ctrl is not None else ""
        _apply_stt_model_visibility(dlg, raw)

    best_effort(_sync, "Error syncing STT provider controls")


def sync_acp_model_ui(dlg: Any) -> None:
    def _sync() -> None:
        backend_ctrl = get_optional(dlg, "agent_backend__backend_id")
        schema = get_config_schema("agent_backend.backend_id") or {}
        value = stored_select_value(str(backend_ctrl.getText() or ""), schema.get("options")) if backend_ctrl else ""
        acp_ids = {o.get("value") for o in schema.get("options") or [] if isinstance(o, dict)} - {"builtin"}
        # Disable rather than hide: setVisible on a later dialog step paints
        # the control onto General (unocontrolcontainer.cxx:implUpdateVisibility).
        # Unknown or partially typed backend text resolves to builtin, so it disables too.
        enabled = str(value).strip().lower() in acp_ids
        for name in ("agent_backend__model", "label_agent_backend__model"):
            ctrl = get_optional(dlg, name)
            if ctrl is not None:
                set_control_enabled(ctrl, enabled)

    best_effort(_sync, "Error syncing ACP model controls")


def sync_tts_ui(dlg: Any) -> None:
    try:
        from plugin.audio.tts_voices import (
            clean_provider_name,
            clean_voice_name,
            pick_voice_id,
            resolve_voice_context,
            voice_choice_to_id,
        )

        prov_ctrl = get_optional(dlg, "audio__tts_provider")
        model_ctrl = get_optional(dlg, "audio__tts_model")
        voice_ctrl = get_optional(dlg, "audio__tts_voice")

        raw_prov = str(prov_ctrl.getText() or "") if prov_ctrl else ""
        provider = clean_provider_name(raw_prov)
        raw_model = str(model_ctrl.getText() or "") if model_ctrl else ""
        endpoint = _dialog_endpoint_url(dlg)

        if model_ctrl:
            set_control_enabled(model_ctrl, provider == "endpoint")

        if voice_ctrl:
            context = resolve_voice_context(
                provider, raw_model, endpoint=endpoint,
            )
            catalog = context.rows
            labels = tuple(opt["label"] for opt in catalog)

            model = voice_ctrl.getModel()
            if model is not None:
                current_items = model.StringItemList
                # UNO returns a tuple. A missing list is not one — assigning
                # is what fills the dropdown. Do not iterate arbitrary objects.
                if not isinstance(current_items, (tuple, list)) or tuple(current_items) != labels:
                    model.StringItemList = labels

            # Empty catalog: OpenRouter or Together speech model with no voice
            # list yet. Leave the combo editable. Do not fill it with alloy.
            if not catalog:
                return

            current_text = str(voice_ctrl.getText() or "")
            # Display text is the parenthetical, not the id. Match this list.
            current_id = voice_choice_to_id(current_text, catalog)
            stored = clean_voice_name(str(get_config(f"audio.tts_voice_{context.family}") or ""))
            chosen = pick_voice_id(
                family=context.family,
                model=raw_model,
                options=catalog,
                current_id=current_id,
                stored_id=stored,
            )

            target_label = next((opt["label"] for opt in catalog if opt["value"] == chosen), "")
            # Promote a raw voice id (or a previous family's label) to the catalog label.
            if target_label and current_text != target_label:
                voice_ctrl.setText(target_label)
    except Exception:
        log.exception("Error syncing TTS UI settings")


class _SyncComboListener(BaseListener, XItemListener, XTextListener):
    _dlg: Any
    _sync_fn: Callable[[Any], None]
    _syncing: bool

    def __init__(self, dlg: Any, sync_fn: Callable[[Any], None]) -> None:
        self._dlg = dlg
        self._sync_fn = sync_fn
        self._syncing = False

    def _sync(self) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            self._sync_fn(self._dlg)
        finally:
            self._syncing = False

    def itemStateChanged(self, rEvent: ItemEvent) -> None:
        self._sync()

    def textChanged(self, rEvent: TextEvent) -> None:
        self._sync()


class _TtsTestProgressBox:
    """Modeless Speech status for on-demand Piper/Kokoro downloads during Test voice.

    Native MessageBox.execute() cannot be closed from a download-completion
    callback (main thread is inside execute). This box uses setVisible and is
    dismissed via clear() on the UNO thread, or OK if the user dismisses early.
    """

    _ctx: Any
    _dlg: Any
    _top_listener: Any
    _closed: bool

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self._dlg = None
        self._top_listener = None
        self._closed = False

    def show_or_update(self, message: str) -> None:
        if self._closed:
            return

        def _update() -> None:
            if self._dlg is None:
                self._open(message)
            else:
                msg_ctrl = self._dlg.getControl("Msg")
                if msg_ctrl is not None:
                    msg_ctrl.getModel().Label = message

        best_effort(_update, "TTS test progress update")

    def _open(self, message: str) -> None:
        dlg = load_writeragent_dialog("MsgBoxWithCopyDialog", self._ctx)
        if dlg is None:
            # Last resort: blocking box (cannot auto-close). Prefer logging only.
            log.info("TTS test progress (no dialog): %s", message)
            return
        dlg.getModel().Title = _("Speech")
        msg_ctrl = dlg.getControl("Msg")
        if msg_ctrl is not None:
            msg_ctrl.getModel().Label = message
        copy_btn = dlg.getControl("CopyBtn")
        if copy_btn is not None:
            copy_btn.setVisible(False)

        owner = self

        class _OkListener(BaseActionListener):
            def on_action_performed(self, rEvent: Any) -> None:
                del rEvent
                owner.close()

        class _TopWindowListener(BaseTopWindowListener):
            def on_window_closing(self, rEvent: Any) -> None:
                del rEvent
                # Dialog::Close keeps toolkit-created modeless dialogs alive
                # (vcl/source/window/dialog.cxx:Dialog::Close); disposing from
                # inside this callback crashes soffice, so only hide here.
                owner.close(toolkit_teardown=True)

            def on_disposing(self, Source: Any) -> None:
                del Source
                owner._closed = True
                owner._dlg = None

        ok_btn = dlg.getControl("OKBtn")
        if ok_btn is not None:
            ok_btn.addActionListener(_OkListener())
        self._top_listener = _TopWindowListener()
        dlg.addTopWindowListener(self._top_listener)
        self._dlg = dlg
        dlg.setVisible(True)

    def close(self, *, toolkit_teardown: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        dlg = self._dlg
        self._dlg = None
        close_modeless_dialog(dlg, toolkit_teardown=toolkit_teardown, log_label="TTS test progress")


class _TtsTestStatusSink:
    """Worker-facing status sink for Test voice (progress / clear / sticky errors)."""

    _listener: TtsTestVoiceListener

    def __init__(self, listener: TtsTestVoiceListener) -> None:
        self._listener = listener

    def progress(self, message: str) -> None:
        log.info("TTS test progress: %s", message)
        main.post(self._listener._show_progress, message)

    def clear(self) -> None:
        log.info("TTS test progress: clear")
        main.post(self._listener._close_progress)

    def __call__(self, message: str) -> None:
        # Fallback / HTTP body: close any progress box, then blocking MessageBox.
        log.info("TTS test: %s", message)
        def _show() -> None:
            self._listener._close_progress()
            self._listener._status(message)

        main.post(_show)


class TtsTestVoiceListener(BaseActionListener):
    """Settings → Speech: speak a UI-locale sample with the controls on screen.

    OK has not necessarily saved yet. The checkbox, provider, model, voice,
    and speed in this dialog are what the user is trying to hear.
    """

    _ctx: Any
    _dlg: Any
    _progress: _TtsTestProgressBox | None
    _closed: bool
    _speech_gen: int

    def __init__(self, ctx: Any, dialog: Any) -> None:
        self._ctx = ctx
        self._dlg = dialog
        self._progress = None
        self._closed = False
        # A cut-off test still posts on_complete; only the current generation
        # may close the progress box.
        self._speech_gen = 0

    def on_action_performed(self, rEvent: Any) -> None:
        del rEvent
        try:
            self._speak_sample()
        except Exception:
            log.exception("TTS test voice failed")
            self._status(_("Could not play the voice sample."))

    def _status(self, message: str) -> None:
        """Tell the user why the sample did not play. A failed box must not close Settings."""
        log.info("TTS test: %s", message)
        msgbox(self._ctx, _("Speech"), message)

    def _show_progress(self, message: str) -> None:
        if self._closed:
            return
        if self._progress is None or self._progress._closed:
            self._progress = _TtsTestProgressBox(self._ctx)
        self._progress.show_or_update(message)

    def _close_progress(self) -> None:
        box = self._progress
        self._progress = None
        if box is not None:
            box.close()

    def close(self) -> None:
        self._closed = True
        self._close_progress()

    def _control_text(self, name: str) -> str:
        ctrl = get_optional(self._dlg, name)
        if ctrl is None or not hasattr(ctrl, "getText"):
            return ""
        return str(ctrl.getText() or "")

    def _speak_sample(self) -> None:
        from plugin.audio.tts_service import speak_text_async
        from plugin.audio.tts_voices import (
            clean_provider_name,
            parse_tts_speed,
            tts_test_sample,
            voice_choice_to_id,
            voice_options_for_provider,
        )

        enabled_ctrl = get_optional(self._dlg, "audio__tts_enabled")
        if enabled_ctrl is not None and is_checkbox_control(enabled_ctrl):
            enabled = get_checkbox_state(enabled_ctrl) == 1
        else:
            enabled = bool(get_config("audio.tts_enabled"))
        if not enabled:
            self._status(
                _("Speech output is off. Turn on Enable Speech Output (TTS) to hear this voice.")
            )
            return

        raw_prov = self._control_text("audio__tts_provider")
        raw_model = self._control_text("audio__tts_model")
        raw_voice = self._control_text("audio__tts_voice")
        raw_speed = self._control_text("audio__tts_speed")
        sample = tts_test_sample()
        options = voice_options_for_provider(
            raw_prov,
            raw_model,
            endpoint=_dialog_endpoint_url(self._dlg),
        )
        voice = voice_choice_to_id(raw_voice, options) if raw_voice.strip() else ""
        # Kokoro's Misaki-vs-espeak choice runs inside speak on this sample.
        log.info(
            "TTS test: provider=%s model=%s voice=%s",
            clean_provider_name(raw_prov) if raw_prov else "",
            raw_model,
            voice,
        )

        # Progress downloads use a modeless box that clear() auto-closes.
        # Sticky errors (HTTP body, fallback) still use MessageBox via __call__.
        on_status = _TtsTestStatusSink(self)

        self._speech_gen += 1
        speech_gen = self._speech_gen

        def _on_complete() -> None:
            def _close_if_current() -> None:
                if speech_gen != self._speech_gen:
                    return
                self._close_progress()

            main.post(_close_if_current)

        speak_text_async(
            sample,
            on_status=on_status,
            on_complete=_on_complete,
            provider=raw_prov or None,
            model=raw_model or None,
            voice=voice or None,
            speed=parse_tts_speed(raw_speed) if raw_speed.strip() else None,
            enabled=True,
        )


class ApiKeyTextListener(BaseListener, XTextListener):
    _el: Any

    def __init__(self, endpoint_listener: Any) -> None:
        self._el = endpoint_listener
    def textChanged(self, rEvent: TextEvent) -> None:
        if not self._el._syncing_api_key:
            self._el._user_edited_key = True
        self._el._schedule_debounced_models_fetch()


def _provider_for_catalog(resolved: str) -> str | None:
    return (
        get_provider_from_endpoint(resolved)
        if resolved and endpoint_url_suitable_for_v1_models_fetch(resolved)
        else None
    )


def _catalog_family(resolved: str) -> str:
    """Catalog identity for comparing Settings fills: provider name, else normalized URL."""
    return _provider_for_catalog(resolved) or resolved


class EndpointCombinedListener(BaseListener, XItemListener, XTextListener):
    _dlg: Any
    _ctx: Any
    _ctrl: Any
    _debounce_gen: int
    _closed: bool
    _timer: threading.Timer | None
    _synced_endpoint: str | None
    _applied_catalog: tuple[str, str] | None
    _painted_identity: str
    _painted_models: dict[str, str]
    grammar_painted_endpoint: str
    _pending_key_ref: str | None

    def __init__(self, dialog: Any, context: Any, combo_ctrl: Any) -> None:
        self._dlg = dialog
        self._ctx = context
        self._ctrl = combo_ctrl
        self._debounce_gen = 0
        self._closed = False
        self._timer = None
        self._pending_key_ref = None
        # Endpoint + live key last painted from the in-memory catalog.
        # A later keystroke with the same pair must not refetch or rewrite.
        self._applied_catalog = None
        # Catalog identity (provider, else normalized URL) the model combos were last filled for.
        # Initialized to the saved endpoint's identity so the first fill compares against it.
        self._painted_identity = _catalog_family(normalize_endpoint_url(get_current_endpoint()))
        # lru_key to the model id last painted for _painted_identity; box text that differs is the user's edit.
        self._painted_models = {}
        self.grammar_painted_endpoint = normalize_endpoint_url(get_current_endpoint())

        # URL whose saved key the field was last aligned to. Set from the
        # combo at attach time so the first keystroke is a change, not a baseline.
        opened = str(combo_ctrl.getText() or "") if combo_ctrl is not None else ""
        self._synced_endpoint = endpoint_from_selector_text(opened) or None
        # True once the user types in the key field after the last URL sync.
        self._user_edited_key: bool = False
        # Set while _sync_api_key writes the field, so that write is not an edit.
        self._syncing_api_key: bool = False

        self._clear_test_status()
        self._show_key_storage(self._synced_endpoint)

    def _show_key_storage(self, endpoint: str | None) -> None:
        lbl = get_optional(self._dlg, "label_api_key")
        if lbl is not None:
            where = secret_location_label(api_key_slot_value(endpoint or ""))
            set_control_text(lbl, _("API Key ({where}):").format(where=where))

    def _clear_test_status(self) -> None:
        # A new endpoint must not keep the last connection-test line on screen.
        lbl_status = get_optional(self._dlg, "lbl_test_status")
        if lbl_status:
            set_control_text(lbl_status, "")

    def _typed_api_key(self, ak_ctrl: Any) -> str:
        """Field text, or '' when it holds a keystore ref (unreadable keys must never be sent)."""
        text = get_control_text(ak_ctrl)
        return "" if keystore.is_ref(text) else text

    def _api_key_override(self) -> str | None:
        """Live key field, or None when absent or a keystore read is pending.

        None means use the saved key (presence checks in combobox population,
        saved-key hash in catalog lookups). A string, including "", is the
        effective key for the target endpoint. Keystore refs are never returned.
        """
        if self._key_read_pending():
            return None
        ak_ctrl = get_optional(self._dlg, "api_key")
        if not ak_ctrl:
            return None

        from plugin.chatbot.settings_dialog import effective_api_key

        typed_key = self._typed_api_key(ak_ctrl)
        saved_endpoint = get_current_endpoint()
        target_endpoint = endpoint_from_selector_text(self._ctrl.getText())
        saved_key = cached_api_key_for_endpoint(saved_endpoint)
        target_key = cached_api_key_for_endpoint(target_endpoint)

        return effective_api_key(
            typed_key,
            saved_endpoint,
            target_endpoint,
            saved_key,
            target_key,
            self._user_edited_key,
        )

    @staticmethod
    def _key_slot(key: str | None) -> str:
        return "" if key is None else key

    def _catalog_identity(self, resolved: str) -> tuple[str, str]:
        """Endpoint plus the live key. A missing key field and an empty one share the "" slot."""
        return (resolved, self._key_slot(self._api_key_override()))

    def _apply_catalog(self, resolved: str, models: Any = None) -> None:
        self._applied_catalog = self._catalog_identity(resolved)
        self._apply_dropdowns(resolved, models=models)

    def _apply_warm_catalog(self, resolved: str, key: str | None) -> None:
        self._applied_catalog = (resolved, self._key_slot(key))
        self._apply_dropdowns(
            resolved,
            models=cached_text_models(resolved, api_key_override=key),
        )

    def _apply_dropdowns(self, resolved: str, models: Any = None) -> None:
        key_ov = self._api_key_override()
        resolved_provider = _provider_for_catalog(resolved)
        identity = _catalog_family(resolved)
        same = bool(identity) and identity == self._painted_identity
        self._painted_identity = identity

        text_models = (
            drop_non_text_models(resolved, models, api_key_override=key_ov)
            if isinstance(models, list) else models
        )
        image_models = (
            cached_image_models(resolved, api_key_override=key_ov)
            if models is not None
            else None
        )
        # Speech rows need the full models list because Together speech ids are prefix-matched from it.
        rows = (
            (get_optional(self._dlg, "text_model"), get_text_model(), _MODEL_LRU_KEYS["text_model"], text_models),
            (get_optional(self._dlg, "audio__stt_model"), get_stt_model(), _MODEL_LRU_KEYS["audio__stt_model"], self._speech_remote_models(resolved, resolved_provider, models, "stt", key_ov)),
            (get_optional(self._dlg, "audio__tts_model"), get_tts_model(), _MODEL_LRU_KEYS["audio__tts_model"], self._speech_remote_models(resolved, resolved_provider, models, "tts", key_ov)),
            (get_optional(self._dlg, "image_model"), get_image_model(), "image_model_lru", image_models),
        )
        for ctrl, fallback, lru_key, remote in rows:
            if ctrl:
                # Same catalog identity: refill from the last painted id. Box text that differs is
                # the user's edit, possibly half typed, so keep the box and do not list the text.
                # ``fallback`` (the saved model) applies only before the first paint; after a
                # switch it belongs to another catalog identity.
                # Catalog identity switch: discard the box text. A leftover id (e.g. OpenRouter
                # ``inception/mercury-2.5`` on Together) is often missing from ``DEFAULT_MODELS``,
                # so ``_is_incompatible_model_for_provider`` will not drop it.
                current = self._painted_models.get(lru_key, fallback) if same else ""
                typed = sanitize_model_combobox_value(str(ctrl.getText() or ""))
                shown = populate_combobox_with_lru(
                    ctrl,
                    current,
                    lru_key,
                    resolved,
                    remote_models=remote,
                    api_key_override=key_ov,
                    keep_text=same and typed not in ("", current),
                )
                # A placeholder is not a model: keep what it replaced so re-entering the key restores it.
                self._painted_models[lru_key] = sanitize_model_combobox_value(shown) or current
                if lru_key == _MODEL_LRU_KEYS["audio__tts_model"]:
                    sync_tts_ui(self._dlg)

        grammar_ctrl = get_optional(self._dlg, "doc__grammar_proofreader_model")
        if grammar_ctrl:
            # Track the exact normalized URL rather than _painted_identity (provider):
            # two endpoints with the same provider (e.g. two Ollama hosts) have distinct
            # grammar slots, and keep_blank=True preserves an empty slot instead of
            # substituting the chat model.
            target_ep = normalize_endpoint_url(resolved)
            ep_changed = target_ep != self.grammar_painted_endpoint
            self.grammar_painted_endpoint = target_ep
            raw_text = str(grammar_ctrl.getText() or "")
            if ep_changed:
                g_current = get_stored_grammar_model(resolved)
                g_keep_text = False
            else:
                g_prev = self._painted_models.get("grammar_model")
                g_base = g_prev if g_prev is not None else get_stored_grammar_model(resolved)
                g_typed = sanitize_model_combobox_value(raw_text)
                if not g_typed and not is_model_combobox_placeholder(raw_text):
                    g_current = ""
                    g_keep_text = False
                else:
                    g_current = g_base
                    g_keep_text = g_typed not in ("", g_current)
            g_shown = populate_combobox_with_lru(
                grammar_ctrl,
                g_current,
                "model_lru",
                resolved,
                remote_models=text_models,
                api_key_override=key_ov,
                keep_text=g_keep_text,
                keep_blank=True,
            )
            self._painted_models["grammar_model"] = sanitize_model_combobox_value(g_shown) or g_current

    def _speech_remote_models(
        self,
        resolved: str,
        resolved_provider: str | None,
        models: Any,
        kind: str,
        key_ov: str | None,
    ) -> Any:
        """Ids for the Speech-tab STT or TTS combo.

        OpenRouter's unfiltered ``/v1/models`` list is not a speech catalog, and
        ``output_modalities=audio`` is music (Lyria / gpt-audio), not TTS.
        Together has no modality filter. The combo is the documented serverless
        audio catalog (every ``tts`` / ``default_tts`` or ``stt`` / ``default_audio``
        row), plus remote ids that share those families when ``/v1/models``
        happens to list them.
        """
        if resolved_provider == "together":
            from plugin.framework.default_models import together_speech_ids

            remote = models if isinstance(models, list) else None
            # No key and no fetched catalog yet: same placeholder as the text combo.
            if not override_has_key(key_ov, resolved) and remote is None:
                return None
            return together_speech_ids(kind, remote)
        if resolved_provider != "openrouter":
            return models
        # The modality GET runs in _bg_fetch. A cache miss stays empty rather
        # than blocking the UI thread on speech or transcription.
        if not isinstance(models, list):
            return None
        fetch = cached_tts_models if kind == "tts" else cached_stt_models
        found = fetch(resolved, api_key_override=key_ov)
        return found if isinstance(found, list) else None

    def _cancel_pending(self) -> int:
        if self._timer:
            self._timer.cancel()
        self._debounce_gen += 1
        return self._debounce_gen

    def _start_bg_fetch(self, gen: int, resolved: str, name: str) -> None:
        key_ov = self._api_key_override()
        ctrl = get_optional(self._dlg, "audio__tts_model")
        tts_model_id = str(ctrl.getText() or "").strip() if ctrl is not None else ""
        run_in_background(
            lambda: self._bg_fetch(gen, resolved, tts_model_id, key_ov), name=name,
        )

    def close(self) -> None:
        self._closed = True
        self._cancel_pending()

    def _api_key_field_follows_saved(self, ak_ctrl: Any, previous: str | None) -> bool:
        """True when the field is empty or still shows the saved key for *previous*."""
        current = self._typed_api_key(ak_ctrl)
        if not current.strip():
            return True
        if not previous:
            return False
        return current == str(cached_api_key_for_endpoint(previous) or "")

    def _key_read_pending(self) -> bool:
        if not self._pending_key_ref:
            return False
        ak_ctrl = get_optional(self._dlg, "api_key")
        return ak_ctrl is not None and get_control_text(ak_ctrl) == self._pending_key_ref

    def start_key_read(self, resolved: str) -> None:
        """Start an async keystore read when the ``api_key`` field holds an uncached ref."""
        ak_ctrl = get_optional(self._dlg, "api_key")
        if ak_ctrl is None:
            self._pending_key_ref = None
            return
        text = get_control_text(ak_ctrl)
        if not keystore.is_ref(text):
            self._pending_key_ref = None
            return
        self._pending_key_ref = text
        self._cancel_pending()
        read_secret_in_background(
            ak_ctrl,
            text,
            read=lambda: get_api_key_for_endpoint(resolved),
            on_done=lambda: self._on_key_read(resolved),
            is_closed=lambda: self._closed,
        )

    def _on_key_read(self, resolved: str) -> None:
        from plugin.framework.client.auth import provider_requires_api_key

        self._pending_key_ref = None
        key_text = api_key_field_text(resolved)
        key_read = not keystore.is_ref(key_text)
        if key_read:
            ak_ctrl = get_optional(self._dlg, "api_key")
            if ak_ctrl is not None:
                self._syncing_api_key = True
                try:
                    set_control_text(ak_ctrl, key_text)
                finally:
                    self._syncing_api_key = False
                self._user_edited_key = False
        provider = get_provider_from_endpoint(resolved)
        if key_read or not (provider and provider_requires_api_key(provider)):
            self._schedule_debounced_models_fetch()

    def _sync_api_key(self, *, force: bool = False) -> None:
        """Load the saved key when the resolved endpoint changes.

        Rewrite the field only when the resolved URL changes, and only
        if it is empty or still holds the previous URL's saved key. Writing
        get_api_key_for_endpoint on every keystroke wipes a pasted key when
        one character of the URL changes, and OK then stores the restored
        value. Preset clicks pass force=True and always load that preset's
        saved key.
        """
        resolved = endpoint_from_selector_text(self._ctrl.getText())
        self._clear_test_status()
        if not resolved:
            return
        previous = self._synced_endpoint
        if not force and previous == resolved:
            return
        ak_ctrl = get_optional(self._dlg, "api_key")
        if ak_ctrl is not None and (force or self._api_key_field_follows_saved(ak_ctrl, previous)):
            self._syncing_api_key = True
            try:
                set_control_text(ak_ctrl, api_key_field_text(resolved))
            finally:
                self._syncing_api_key = False
            self._user_edited_key = False
        self._synced_endpoint = resolved
        self._show_key_storage(resolved)
        self.start_key_read(resolved)

    def _bg_fetch(self, gen: int, resolved: str, tts_model_id: str = "", key_ov: str | None = None) -> None:
        if self._closed or gen != self._debounce_gen: return

        models = (
            fetch_available_models(resolved, api_key_override=key_ov)
            if resolved and endpoint_url_suitable_for_v1_models_fetch(resolved)
            else None
        )
        provider = _provider_for_catalog(resolved)
        # Image/speech/voice catalog GETs run on the worker; apply_ui reads warmed caches only.
        if provider in {"openrouter", "together"}:
            fetch_available_image_models(resolved, api_key_override=key_ov)
            if provider == "openrouter":
                fetch_available_tts_models(resolved, api_key_override=key_ov)
                fetch_available_stt_models(resolved, api_key_override=key_ov)
            else:
                # Ask for the model captured on the UI thread, then list-all
                # so the other Speech rows and the warm check stay filled.
                # A list-all memo does not fill the ?model= entry the combo
                # asked for, and sync_ui must not GET /v1/voices on the UI
                # thread. apply_ui only reads cached_tts_supported_voices.
                if tts_model_id:
                    fetch_together_tts_voices(
                        resolved, model_id=tts_model_id, api_key_override=key_ov,
                    )
                fetch_together_tts_voices(resolved, api_key_override=key_ov)

        def apply_ui() -> None:
            if self._closed or gen != self._debounce_gen: return
            if endpoint_from_selector_text(self._ctrl.getText()) != resolved: return
            self._apply_catalog(resolved, models=models)

        main.post(apply_ui)

    def _schedule_debounced_models_fetch(self) -> bool:
        """Return True when the endpoint's catalog was warm (painted now or already painted)."""
        if self._key_read_pending():
            self._cancel_pending()
            return False
        resolved = endpoint_from_selector_text(self._ctrl.getText())
        # Once per process for this endpoint+key. A warm memo fills the combos
        # and must not start a timer or a worker. The same pair already painted
        # is not painted again: typing must not rewrite fields. Test Connection
        # is the recheck.
        key = self._api_key_override()
        if resolved and settings_catalog_is_warm(resolved, api_key_override=key):
            self._cancel_pending()
            if (resolved, self._key_slot(key)) != self._applied_catalog:
                self._apply_warm_catalog(resolved, key)
            return True
        gen = self._cancel_pending()

        def _fetch() -> None:
            if self._closed or gen != self._debounce_gen:
                return
            resolved = endpoint_from_selector_text(self._ctrl.getText())
            if resolved:
                self._start_bg_fetch(gen, resolved, "settings-fetch")

        self._timer = threading.Timer(1.0, lambda: main.post(_fetch))
        self._timer.daemon = True
        self._timer.start()
        return False

    def force_catalog_refresh(self) -> None:
        """Clear this endpoint+key memo and refetch off the UI thread."""
        if self._key_read_pending():
            return
        resolved = endpoint_from_selector_text(self._ctrl.getText())
        if not resolved:
            return
        key_ov = self._api_key_override()
        clear_settings_catalog_cache(resolved, api_key_override=key_ov)
        gen = self._cancel_pending()
        self._start_bg_fetch(gen, resolved, "settings-recheck")

    def textChanged(self, rEvent: TextEvent) -> None:
        # A typed URL reloads that URL's saved key, but only while the field
        # still follows the saved key (_api_key_field_follows_saved). A key the
        # user typed stays. Without this, the debounced fetch sent the previous
        # endpoint's key to the newly typed URL. A warm catalog is not refetched.
        del rEvent
        self._sync_api_key()
        if not self._schedule_debounced_models_fetch():
            self._paint_stored_dropdowns_for_typed_endpoint()

    @staticmethod
    def _has_stored_endpoint_state(target: str) -> bool:
        """True when *target* is a preset or has saved endpoint/model/key/grammar state."""
        if any(normalize_endpoint_url(url) == target for _label, url in ENDPOINT_PRESETS):
            return True
        ep_lru = get_config("endpoint_lru")
        if isinstance(ep_lru, list) and any(normalize_endpoint_url(u) == target for u in ep_lru):
            return True
        if api_key_slot_value(target) or get_stored_grammar_model(target):
            return True
        return any(
            bool(get_config(lru_config_key(k, target)))
            for k in (*_MODEL_LRU_KEYS.values(), "image_model_lru")
        )

    def _paint_stored_dropdowns_for_typed_endpoint(self) -> None:
        """Show the typed endpoint's stored model values while not warm.

        Called only when `_schedule_debounced_models_fetch` returned False (the
        endpoint is cold or its key read is still pending). The debounced fetch
        lands about 1 s or more later; without this the combos show the previous
        endpoint until then. Paints only when the text resolves to a known
        endpoint other than the one painted.
        """
        resolved = endpoint_from_selector_text(self._ctrl.getText())
        if not resolved:
            return
        target = normalize_endpoint_url(resolved)
        # grammar_painted_endpoint tracks the URL every model combo was last painted for.
        if not target or target == self.grammar_painted_endpoint:
            return
        # Half-typed URLs are unknown; repainting them on each keystroke would replace unsaved model edits,
        # and they have nothing stored to show anyway.
        if not self._has_stored_endpoint_state(target):
            return
        # The combos now show resolved, so the last applied warm catalog no longer matches the
        # screen; without this, _schedule_debounced_models_fetch skips typing back to that
        # endpoint as already painted.
        self._applied_catalog = None
        self._apply_dropdowns(resolved, models=None)

    def itemStateChanged(self, rEvent: ItemEvent) -> None:
        idx = rEvent.Selected
        if idx < 0: return
        item = self._ctrl.getItem(idx)
        if not item: return

        url = endpoint_from_selector_text(item)
        if url: self._ctrl.setText(url)

        gen = self._cancel_pending()
        # Capture debounce gen and endpoint on the UI thread before the worker starts.
        resolved = endpoint_from_selector_text(self._ctrl.getText())
        if resolved:
            self._sync_api_key(force=True)
            if self._key_read_pending():
                self._apply_dropdowns(resolved, models=None)
                return
            key = self._api_key_override()
            if settings_catalog_is_warm(resolved, api_key_override=key):
                self._apply_warm_catalog(resolved, key)
                return
            # LRU plus defaults now. The catalog GET is the worker below.
            self._apply_dropdowns(resolved, models=None)
            self._start_bg_fetch(gen, resolved, "settings-select")


# ── Helper for module tabs ───────────────────────────────────────────

def setup_module_tabs(dlg: Any) -> None:
    """Register action listeners for module-specific tabs in the Settings dialog."""
    # Map button ID to step index (starting from 3 for module tabs)
    # Core tabs: 1=Chat, 2=Image
    step = 3
    for m in settings_tab_order.iter_settings_tab_modules(cast("list[dict[str, Any]]", _manifest.MODULES)):
        m_name = str(m.get("name", ""))
        prefix = m_name.replace(".", "_")
        btn_id = f"btn_tab_{prefix}"
        btn = get_optional(dlg, btn_id)
        if btn:
            btn.addActionListener(TabListener(dlg, step))
            step += 1


class DownloadAudioListener(_CtxDlgActionListener):
    """Settings → Python: download audio binaries and pure Python dependencies from GitHub."""

    def on_action_performed(self, rEvent: Any) -> None:
        from plugin.scripting.native_binaries import ensure_native_binaries_on_path, run_audio_download
        from plugin.scripting.payload_codec import invalidate_host_cython_accelerator

        def bind_downloaded_audio_on_main() -> None:
            # sys.path insert plus sys.modules and accelerator globals.
            # ScriptingVenvTestListener does the same work on this thread
            # before its probe; the download cannot, because the files are
            # not on disk yet.
            ensure_native_binaries_on_path()
            invalidate_host_cython_accelerator()

        def probe(on_display: Callable[[str], None], on_status: Callable[[str], None]) -> tuple[bool, str]:
            # The download stays on the probe worker. Appending audio_binaries
            # to sys.path and clearing the Cython accelerator must run on the
            # main thread via main.call. VenvProbeProgressDialog
            # runs probe_fn with run_in_background while execute() pumps VCL;
            # that nested loop already dispatches AsyncCallback for the
            # progress lines, so the bind does not wait on a thread blocked
            # outside the message loop.
            run_audio_download(on_display, on_status)
            main.call(bind_downloaded_audio_on_main)
            return True, ""

        VenvProbeProgressDialog(self._ctx, parent_dlg=self._dlg).run_modal_probe(
            probe,
            title=N_("Audio Library Download"),
            append_log=True,
        )


# ── MCP UI Integration ───────────────────────────────────────────────

from plugin.mcp_server.mcp_ui import (
    CopyMcpConfigListener,
    McpSnippetListener,
    TestTunnelListener,
    clear_active_settings_dialog,
    set_active_settings_dialog,
    sync_mcp_config_snippet,
)

__all__ = [
    "DownloadAudioListener",
    "EndpointCombinedListener",
    "ProviderStarterListener",
    "SettingsDialog",
    "TestConnectionListener",
    "input_box",
    "settings_box",
    "setup_module_tabs",
    "sync_acp_model_ui",
    "sync_stt_ui",
    "sync_tts_ui",
]
