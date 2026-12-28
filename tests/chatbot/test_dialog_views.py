from typing import Any, NamedTuple
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.dialog_views import (
    SettingsDialog,
    setup_module_tabs,
)
from plugin.framework.client.model_fetcher import ENDPOINT_PRESETS
from plugin.tests.testing_utils import DisposedException
from tests.harness.strip_bundle import skip_if_release_build


class TestInputBoxExtraTokens:
    def _mock_dialog(self, *, execute_ok=True):
        dlg = MagicMock()
        edit_ctrl = MagicMock()
        prompt_ctrl = MagicMock()
        prompt_ctrl.getText.return_value = ""
        extend_tokens_ctrl = MagicMock()
        extra_tokens_ctrl = MagicMock()

        def get_control(name):
            controls = {
                "label": MagicMock(),
                "edit": edit_ctrl,
                "prompt_selector": prompt_ctrl,
                "extend_max_tokens": extend_tokens_ctrl,
                "edit_extra_tokens": extra_tokens_ctrl,
            }
            return controls[name]

        dlg.getControl.side_effect = get_control
        dlg.execute.return_value = execute_ok

        def optional_side_effect(d, name):
            if name == "model_selector":
                return None
            if name == "extend_max_tokens":
                return extend_tokens_ctrl
            if name == "edit_extra_tokens":
                return extra_tokens_ctrl
            return None

        return dlg, edit_ctrl, extend_tokens_ctrl, extra_tokens_ctrl, optional_side_effect

    @patch("plugin.chatbot.dialog_views.populate_combobox_with_lru")
    @patch("plugin.chatbot.dialog_views.load_writeragent_dialog")
    @patch("plugin.chatbot.dialog_views.init_logging")
    def test_input_box_loads_selection_token_fields_from_config(
        self, _init_log, mock_load, _populate,
    ):
        from plugin.chatbot.dialog_views import input_box

        ctx = MagicMock()
        dlg, _edit_ctrl, extend_tokens_ctrl, extra_tokens_ctrl, optional_side_effect = self._mock_dialog(execute_ok=False)
        mock_load.return_value = dlg

        def config_side_effect(key):
            if key == "additional_instructions":
                return ""
            return {
                "chatbot.extend_selection_max_tokens": 1200,
                "chatbot.edit_selection_max_new_tokens": 750,
            }[key]

        with patch("plugin.chatbot.dialog_views.get_config", side_effect=config_side_effect), \
             patch("plugin.chatbot.dialog_views.set_control_text") as mock_set_text, \
             patch("plugin.chatbot.dialog_views.get_optional", side_effect=optional_side_effect):
            result = input_box(ctx, "msg", "title", "")

        mock_load.assert_called_once_with("EditInputDialog", ctx)
        assert result == ("", "")
        mock_set_text.assert_any_call(extend_tokens_ctrl, "1200")
        mock_set_text.assert_any_call(extra_tokens_ctrl, "750")

    @pytest.mark.parametrize(
        ("extend_tokens", "extra_tokens"),
        [("1500", "250"), ("1", "99999")],
    )
    @patch("plugin.chatbot.dialog_views.populate_combobox_with_lru")
    @patch("plugin.chatbot.dialog_views.load_writeragent_dialog")
    @patch("plugin.chatbot.dialog_views.init_logging")
    def test_input_box_saves_selection_token_fields_on_ok(
        self, _init_log, mock_load, _populate, extend_tokens, extra_tokens,
    ):
        from plugin.chatbot.dialog_views import input_box

        ctx = MagicMock()
        dlg, edit_ctrl, extend_tokens_ctrl, extra_tokens_ctrl, optional_side_effect = self._mock_dialog(execute_ok=True)
        edit_ctrl.getText.return_value = "rewrite this"
        mock_load.return_value = dlg

        def control_text_side_effect(c):
            if c is extend_tokens_ctrl:
                return extend_tokens
            if c is extra_tokens_ctrl:
                return extra_tokens
            return "rewrite this"

        with patch("plugin.chatbot.dialog_views.get_control_text", side_effect=control_text_side_effect), \
             patch("plugin.chatbot.dialog_views.save") as mock_save, \
             patch("plugin.chatbot.dialog_views.get_optional", side_effect=optional_side_effect):
            text, _prompt = input_box(ctx, "msg", "title", "")

        assert text == "rewrite this"
        mock_save.assert_called_once_with({
            "chatbot.extend_selection_max_tokens": extend_tokens,
            "chatbot.edit_selection_max_new_tokens": extra_tokens,
        })

    @patch("plugin.chatbot.dialog_views.init_logging")
    def test_input_box_raises_when_dialog_missing(self, _init_log):
        from plugin.chatbot.dialog_views import input_box
        from plugin.framework.errors import UnoObjectError

        with patch("plugin.chatbot.dialog_views.load_writeragent_dialog", return_value=None) as mock_load:
            with pytest.raises(UnoObjectError):
                input_box(MagicMock(), "msg")
        mock_load.assert_called_once()

    @patch("plugin.chatbot.dialog_views.load_writeragent_dialog")
    @patch("plugin.chatbot.dialog_views.init_logging")
    def test_input_box_model_selector_skips_remote_fetch(
        self, _init_log, mock_load,
    ):
        """Edit/Extend must not fetch /v1/models on the UI thread."""
        from plugin.chatbot.dialog_views import input_box

        ctx = MagicMock()
        dlg, _edit_ctrl, _extend, _extra, _unused = self._mock_dialog(execute_ok=False)
        dlg.getControl("prompt_selector").getItemCount.return_value = 0
        model_selector = MagicMock()
        model_selector.getItemCount.return_value = 0
        mock_load.return_value = dlg

        def optional_side_effect(_dlg, name):
            if name == "model_selector":
                return model_selector
            return None

        with patch("plugin.chatbot.dialog_views.get_optional", side_effect=optional_side_effect), \
             patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="http://127.0.0.1:9"), \
             patch("plugin.chatbot.dialog_views.get_text_model", return_value="llama3"), \
             patch("plugin.framework.client.requests.sync_request") as mock_sync:
            input_box(ctx, "msg", "title", "")

        mock_sync.assert_not_called()
        model_selector.addItems.assert_called()


class TestSettingsDialogLoad:
    def test_create_dialog_raises_when_loader_returns_none(self):
        from plugin.framework.errors import UnoObjectError

        view = SettingsDialog(MagicMock())
        with patch("plugin.chatbot.dialog_views.load_writeragent_dialog", return_value=None):
            with pytest.raises(UnoObjectError):
                view._create_dialog()


class TestSettingsInitialModelsFetch:
    @pytest.mark.parametrize(
        ("endpoint", "api_key", "expected_scheduled"),
        [
            ("https://openrouter.ai/api", "sk-test", True),
            ("https://openrouter.ai/api", "", False),
            ("http://localhost:11434", None, True),
        ],
    )
    def test_schedule_initial_models_fetch(
        self, endpoint: str, api_key: str | None, expected_scheduled: bool,
    ):
        dlg = SettingsDialog(MagicMock())
        listener = MagicMock()
        dlg._endpoint_listener = listener
        if api_key is None:
            dlg._schedule_initial_models_fetch(endpoint)
        else:
            with (
                patch("plugin.chatbot.dialog_views.api_key_needs_keystore_read", return_value=False),
                patch("plugin.chatbot.dialog_views.cached_api_key_for_endpoint", return_value=api_key),
            ):
                dlg._schedule_initial_models_fetch(endpoint)
        if expected_scheduled:
            listener._schedule_debounced_models_fetch.assert_called_once()
        else:
            listener._schedule_debounced_models_fetch.assert_not_called()


class TestEndpointCombinedListener:
    def test_item_state_changed_applies_dropdowns_before_background_fetch(self):
        from plugin.chatbot.dialog_views import EndpointCombinedListener

        dialog = MagicMock()
        ctx = MagicMock()
        combo = MagicMock()
        combo.getText.return_value = 'https://openrouter.ai/api'
        combo.getItem.return_value = 'OpenRouter'

        listener = EndpointCombinedListener(dialog, ctx, combo)
        apply_calls = []
        bg_calls = []

        def track_apply(*args, **kwargs):
            apply_calls.append((args, kwargs))

        def track_bg(gen, resolved, tts_model_id="", *args, **kwargs):
            bg_calls.append((gen, resolved, tts_model_id))

        listener._apply_dropdowns = track_apply
        listener._bg_fetch = track_bg
        tts_ctrl = MagicMock()
        tts_ctrl.getText.return_value = "cartesia/sonic-2"
        dialog.getControl.side_effect = lambda name: tts_ctrl if name == "audio__tts_model" else MagicMock()

        def run_later(fn, name=None):
            # A newer click bumps the generation before the worker starts.
            # The fetch must keep the generation captured at select time.
            listener._debounce_gen += 50
            fn()

        event = MagicMock()
        event.Selected = 0
        with patch("plugin.chatbot.dialog_views.run_in_background", side_effect=run_later):
            listener.itemStateChanged(event)

        assert len(apply_calls) == 1
        assert apply_calls[0][0][0] == 'https://openrouter.ai/api'
        assert apply_calls[0][1].get('models') is None
        assert len(bg_calls) == 1
        assert bg_calls[0][2] == "cartesia/sonic-2"
        assert bg_calls[0][0] == listener._debounce_gen - 50

    def test_ollama_select_skips_sync_fetch(self):
        from plugin.chatbot.dialog_views import EndpointCombinedListener

        dialog = MagicMock()
        ctx = MagicMock()
        combo = MagicMock()
        combo.getText.return_value = 'http://localhost:11434'
        combo.getItem.return_value = 'Local (Ollama)'

        listener = EndpointCombinedListener(dialog, ctx, combo)
        apply_calls = []

        def track_apply(*args, **kwargs):
            apply_calls.append((args, kwargs))

        listener._apply_dropdowns = track_apply
        listener._bg_fetch = MagicMock()

        event = MagicMock()
        event.Selected = 0
        with patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, name=None: fn()):
            listener.itemStateChanged(event)

        assert len(apply_calls) == 1
        assert apply_calls[0][1].get('models') is None
        listener._bg_fetch.assert_called_once()

    def test_debounced_fetch_with_bad_port_does_not_raise(self):
        from plugin.chatbot.dialog_views import EndpointCombinedListener

        dialog = MagicMock()
        ctx = MagicMock()
        combo = MagicMock()
        combo.getText.return_value = 'http://localhost:1a'
        listener = EndpointCombinedListener(dialog, ctx, combo)
        with patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, name=None: fn()) as mock_bg, \
             patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()), \
             patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", return_value=False):
            listener._schedule_debounced_models_fetch()
            try:
                assert listener._timer is not None
                listener._timer.function()
            finally:
                if listener._timer is not None:
                    listener._timer.cancel()
        mock_bg.assert_called_once()

    def test_apply_dropdowns_openrouter_stt_uses_transcription_models(self):
        from plugin.chatbot.dialog_views import EndpointCombinedListener

        dialog = MagicMock()
        ctx = MagicMock()
        combo = MagicMock()
        listener = EndpointCombinedListener(dialog, ctx, combo)

        text_ctrl = MagicMock()
        text_ctrl.getText.return_value = ''
        stt_ctrl = MagicMock()
        stt_ctrl.getText.return_value = ''
        image_ctrl = MagicMock()
        image_ctrl.getText.return_value = ''

        def get_optional_side_effect(dlg, name):
            return {'text_model': text_ctrl, 'audio__stt_model': stt_ctrl, 'image_model': image_ctrl, 'api_key': None}.get(name)

        populate_calls = []

        def track_populate(ctrl, current, lru_key, endpoint, **kwargs):
            populate_calls.append({'lru_key': lru_key, 'remote_models': kwargs.get('remote_models')})

        speech_ids = ['mistralai/voxtral-mini-transcribe', 'openai/whisper-large-v3']
        with patch('plugin.chatbot.dialog_views.get_optional', side_effect=get_optional_side_effect), \
             patch('plugin.framework.config.get_config', return_value=''), \
             patch('plugin.framework.config.get_current_endpoint', return_value='http://localhost:11434'), \
             patch('plugin.chatbot.dialog_views.cached_stt_models', side_effect=lambda endpoint, api_key_override=None: list(speech_ids)), \
             patch('plugin.chatbot.dialog_views.cached_image_models', side_effect=lambda endpoint, api_key_override=None: []), \
             patch('plugin.chatbot.dialog_views.populate_combobox_with_lru', side_effect=track_populate):
            listener._apply_dropdowns(
                'https://openrouter.ai/api',
                models=['openrouter/fusion', 'openai/gpt-oss-120b'],
            )

        stt_calls = [c for c in populate_calls if c['lru_key'] == 'audio_model_lru']
        text_calls = [c for c in populate_calls if c['lru_key'] == 'model_lru']
        assert len(stt_calls) == 1
        assert stt_calls[0]['remote_models'] == speech_ids
        assert 'openrouter/fusion' not in stt_calls[0]['remote_models']
        assert len(text_calls) == 1
        assert text_calls[0]['remote_models'] is not None

    def test_apply_dropdowns_clears_combo_current_on_provider_switch(self):
        """Provider change must not seed populate with leftover foreign slugs."""
        from plugin.chatbot.dialog_views import EndpointCombinedListener

        dialog = MagicMock()
        ctx = MagicMock()
        combo = MagicMock()
        listener = EndpointCombinedListener(dialog, ctx, combo)

        text_ctrl = MagicMock()
        text_ctrl.getText.return_value = 'inception/mercury-2.5'
        stt_ctrl = MagicMock()
        stt_ctrl.getText.return_value = 'mistralai/voxtral-mini-transcribe'
        image_ctrl = MagicMock()
        image_ctrl.getText.return_value = 'openai/gpt-5-image'
        api_key_ctrl = MagicMock()
        api_key_ctrl.getText.return_value = 'tg-key'

        def get_optional_side_effect(dlg, name):
            return {
                'text_model': text_ctrl,
                'audio__stt_model': stt_ctrl,
                'image_model': image_ctrl,
                'api_key': api_key_ctrl,
            }.get(name)

        populate_calls = []

        def track_populate(ctrl, current, lru_key, endpoint, **kwargs):
            populate_calls.append({'lru_key': lru_key, 'current': current, 'endpoint': endpoint})

        with patch('plugin.chatbot.dialog_views.get_optional', side_effect=get_optional_side_effect), \
             patch('plugin.framework.config.get_current_endpoint', return_value='https://openrouter.ai/api'), \
             patch('plugin.chatbot.dialog_views.populate_combobox_with_lru', side_effect=track_populate):
            listener._apply_dropdowns('https://api.together.xyz', models=None)

        by_key = {c['lru_key']: c for c in populate_calls}
        assert by_key['model_lru']['current'] == ''
        assert by_key['audio_model_lru']['current'] == ''
        assert by_key['image_model_lru']['current'] == ''
        assert by_key['model_lru']['endpoint'] == 'https://api.together.xyz'

    def test_apply_dropdowns_drops_openrouter_slug_from_together_list(self):
        """Regression: uncatalogued OpenRouter LRU ids must not reappear on Together."""
        from plugin.chatbot.dialog_views import EndpointCombinedListener

        dialog = MagicMock()
        ctx = MagicMock()
        combo = MagicMock()
        listener = EndpointCombinedListener(dialog, ctx, combo)

        sticky = 'inception/mercury-2.5'
        text_ctrl = MagicMock()
        text_ctrl.getText.return_value = sticky
        text_ctrl.getItemCount.return_value = 0
        stt_ctrl = MagicMock()
        # Voxtral is OpenRouter's STT default. Whisper Large v3 is a Together catalog id.
        stt_sticky = 'mistralai/voxtral-mini-transcribe'
        stt_ctrl.getText.return_value = stt_sticky
        stt_ctrl.getItemCount.return_value = 0
        image_ctrl = MagicMock()
        image_ctrl.getText.return_value = 'openai/gpt-5-image'
        image_ctrl.getItemCount.return_value = 0
        api_key_ctrl = MagicMock()
        api_key_ctrl.getText.return_value = 'tg-key'
        listener._user_edited_key = True

        def get_optional_side_effect(dlg, name):
            return {
                'text_model': text_ctrl,
                'audio__stt_model': stt_ctrl,
                'image_model': image_ctrl,
                'api_key': api_key_ctrl,
            }.get(name)

        def mock_get_config(key, default=None):
            return [] if isinstance(key, str) and 'lru' in key else ('' if default is None else default)

        with patch('plugin.chatbot.dialog_views.get_optional', side_effect=get_optional_side_effect):
            with patch('plugin.framework.config.get_current_endpoint', return_value='https://openrouter.ai/api'):
                with patch('plugin.chatbot.config_ui_helpers.get_config', side_effect=mock_get_config):
                    listener._apply_dropdowns('https://api.together.xyz', models=None)

        text_items = list(text_ctrl.addItems.call_args[0][0])
        assert sticky not in text_items
        assert text_ctrl.setText.call_args[0][0] != sticky
        assert 'MiniMaxAI/MiniMax-M3' in text_items

        stt_items = list(stt_ctrl.addItems.call_args[0][0])
        assert stt_sticky not in stt_items
        assert 'nvidia/parakeet-tdt-0.6b-v3' in stt_items
        assert 'openai/whisper-large-v3' in stt_items
        image_items = list(image_ctrl.addItems.call_args[0][0])
        assert 'openai/gpt-5-image' not in image_items


class TestSettingsEnhancements:
    @patch("plugin.chatbot.quick_setup.check_endpoint_connection", return_value=(True, "✓ Connected (25ms)"))
    def test_test_connection_listener_action(self, mock_check):
        from plugin.chatbot.dialog_views import TestConnectionListener

        ctx = MagicMock()
        dlg = MagicMock()
        btn_ctrl = MagicMock()
        status_ctrl = MagicMock()
        endpoint_ctrl = MagicMock()
        api_key_ctrl = MagicMock()

        endpoint_ctrl.getText.return_value = "https://openrouter.ai/api"
        api_key_ctrl.getText.return_value = "sk-test-key"

        def get_control_side_effect(name):
            return {
                "btn_test_conn": btn_ctrl,
                "lbl_test_status": status_ctrl,
                "endpoint": endpoint_ctrl,
                "api_key": api_key_ctrl,
            }.get(name)

        dlg.getControl.side_effect = get_control_side_effect

        with patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, **kwargs: fn()), \
             patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()), \
             patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText.return_value):
            ep_listener = MagicMock()
            ep_listener._api_key_override.return_value = "sk-test-key"
            listener = TestConnectionListener(ctx, dlg, ep_listener)
            listener.on_action_performed(MagicMock())

        mock_check.assert_called_once_with("https://openrouter.ai/api", "sk-test-key")
        status_ctrl.setText.assert_called_with("✓ Connected (25ms)")

    @patch("plugin.chatbot.dialog_views.open_url_in_browser")
    def test_provider_starter_listener_action(self, mock_open_url):
        from plugin.chatbot.dialog_views import ProviderStarterListener

        ctx = MagicMock()
        dlg = MagicMock()
        endpoint_ctrl = MagicMock()
        api_key_ctrl = MagicMock()
        ep_listener = MagicMock()

        def get_control_side_effect(name):
            return {
                "endpoint": endpoint_ctrl,
                "api_key": api_key_ctrl,
            }.get(name)

        dlg.getControl.side_effect = get_control_side_effect

        listener = ProviderStarterListener(
            ctx, dlg, "https://api.together.xyz", "https://api.together.ai/settings/api-keys", lambda: ep_listener,
        )
        listener.on_action_performed(MagicMock())

        endpoint_ctrl.setText.assert_called_with("https://api.together.xyz")
        ep_listener._sync_api_key.assert_called_once_with(force=True)
        api_key_ctrl.setFocus.assert_called_once()
        mock_open_url.assert_called_once_with(ctx, "https://api.together.ai/settings/api-keys")

    @patch("plugin.mcp_server.mcp_ui.copy_to_clipboard", return_value=True)
    def test_copy_mcp_config_listener_action(self, mock_copy):
        from plugin.mcp_server.mcp_ui import CopyMcpConfigListener

        ctx = MagicMock()
        dlg = MagicMock()
        snippet_ctrl = MagicMock()
        snippet_ctrl.getText.return_value = '{"mcpServers": {}}'
        btn_ctrl = MagicMock()
        btn_model = MagicMock()
        btn_ctrl.getModel.return_value = btn_model

        def optional_side_effect(d, name):
            if name == "mcp__client_config_snippet":
                return snippet_ctrl
            if name == "mcp__copy_config":
                return btn_ctrl
            return None

        with patch("plugin.mcp_server.mcp_ui.get_optional", side_effect=optional_side_effect), \
             patch("plugin.mcp_server.mcp_ui.get_control_text", return_value='{"mcpServers": {}}'):
            listener = CopyMcpConfigListener(ctx, dlg)
            listener.on_action_performed(MagicMock())

        mock_copy.assert_called_once_with(ctx, '{"mcpServers": {}}')
        assert btn_model.Label == "✓ Copied!"

    def test_mcp_port_text_listener_updates_snippet(self):
        from plugin.mcp_server.mcp_ui import McpSnippetListener

        dlg = MagicMock()
        snippet_ctrl = MagicMock()
        port_ctrl = MagicMock()
        port_ctrl.getValue.return_value = 19999

        def optional_side_effect(d, name):
            if name == "mcp__client_config_snippet":
                return snippet_ctrl
            if name == "mcp__mcp_port":
                return port_ctrl
            return None

        with patch("plugin.mcp_server.mcp_ui.get_optional", side_effect=optional_side_effect), \
             patch("plugin.mcp_server.mcp_ui.set_control_text") as mock_set_text:
            listener = McpSnippetListener(dlg)
            listener.textChanged(MagicMock())

        mock_set_text.assert_called_once()
        args = mock_set_text.call_args[0]
        assert args[0] == snippet_ctrl
        assert "19999" in args[1]


def test_sync_mcp_config_snippet_writes_template_without_a_poll() -> None:
    """A tunnel with no public URL yet writes the template and does not schedule a poll."""
    import json

    from plugin.mcp_server import mcp_ui

    mcp_ui._tested_provider_tunnel_urls.clear()

    snippet = MagicMock()
    port = MagicMock()
    port.getValue.return_value = 18765
    checkbox = MagicMock()
    checkbox.getState.return_value = 1
    provider = MagicMock()
    provider.getText.return_value = "cloudflare"
    controls = {
        "mcp__client_config_snippet": snippet,
        "mcp__mcp_port": port,
        "mcp__tunnel_enabled": checkbox,
        "mcp__tunnel_provider": provider,
    }
    dlg = MagicMock()
    dlg.getControl.side_effect = lambda name: controls.get(name)

    tunnel = MagicMock()
    tunnel.is_running = True
    tunnel.provider = "cloudflare"
    tunnel.public_url = ""
    tunnel.mcp_public_url.return_value = ""

    try:
        with patch("plugin.mcp_server.current_tunnel", return_value=tunnel), \
             patch("time.sleep") as mock_sleep, \
             patch("plugin.framework.worker_pool.run_in_background") as background:
            mcp_ui.sync_mcp_config_snippet(dlg)
            mcp_ui.sync_mcp_config_snippet(dlg)
        mock_sleep.assert_not_called()
        background.assert_not_called()
        written = json.loads(snippet.setText.call_args[0][0])
        assert written["mcpServers"]["libreoffice"]["url"] == "https://<subdomain>.trycloudflare.com/mcp"
    finally:
        mcp_ui._tested_provider_tunnel_urls.clear()


class TestProviderButtonIcons:
    def test_provider_icon_filename_picks_nearest_shipped_size(self):
        from plugin.chatbot.dialog_views import provider_icon_filename

        # Explicit px= is the post-menu-map target (16 / 32 / 48).
        assert provider_icon_filename("openrouter", px=16) == "openrouter_16.png"
        assert provider_icon_filename("huggingface", px=16) == "huggingface_16.png"
        assert provider_icon_filename("together", px=32) == "together_32.png"
        assert provider_icon_filename("nvidia", px=48) == "nvidia_48.png"

    def test_provider_icon_maps_menu_dpi_to_48_on_hidpi(self):
        from plugin.chatbot.dialog_views import provider_icon_filename

        with patch(
            "plugin.chatbot.dialog_views.resolve_menu_icon_pixel_size", return_value=32
        ):
            assert provider_icon_filename("openrouter", ctx=MagicMock()) == "openrouter_48.png"
        with patch(
            "plugin.chatbot.dialog_views.resolve_menu_icon_pixel_size", return_value=16
        ):
            assert provider_icon_filename("openrouter", ctx=MagicMock()) == "openrouter_16.png"
        with patch(
            "plugin.chatbot.dialog_views.resolve_menu_icon_pixel_size", return_value=24
        ):
            assert provider_icon_filename("openrouter", ctx=MagicMock()) == "openrouter_32.png"
        with patch(
            "plugin.chatbot.dialog_views.resolve_menu_icon_pixel_size", return_value=40
        ):
            assert provider_icon_filename("openrouter", ctx=MagicMock()) == "openrouter_48.png"

    def test_apply_sets_image_url_from_extension_assets(self):
        from plugin.chatbot.dialog_views import apply_provider_button_icon

        ctx = MagicMock()
        ctrl = MagicMock()
        model = MagicMock()
        ctrl.getModel.return_value = model

        with patch("plugin.chatbot.dialog_views.get_extension_url", return_value="file:///tmp/oxt"), patch(
            "plugin.chatbot.dialog_views.provider_icon_filename", return_value="openrouter_16.png"
        ):
            apply_provider_button_icon(ctrl, ctx, "openrouter")

        assert model.ImageURL == "file:///tmp/oxt/assets/openrouter_16.png"
        assert model.ImagePosition == 1

    def test_apply_uses_dpi_selected_asset(self):
        from plugin.chatbot.dialog_views import apply_provider_button_icon

        ctx = MagicMock()
        ctrl = MagicMock()
        model = MagicMock()
        ctrl.getModel.return_value = model

        with patch("plugin.chatbot.dialog_views.get_extension_url", return_value="file:///tmp/oxt"), patch(
            "plugin.chatbot.dialog_views.provider_icon_filename", return_value="nvidia_32.png"
        ) as pick:
            apply_provider_button_icon(ctrl, ctx, "nvidia")

        pick.assert_called_once_with("nvidia", ctx=ctx)
        assert model.ImageURL == "file:///tmp/oxt/assets/nvidia_32.png"

    def test_provider_icon_macos_picks_16(self, monkeypatch):
        from plugin.chatbot.dialog_views import provider_icon_filename
        from plugin.framework import menu_icon_dpi as m

        m.reset_menu_icon_dpi_cache()
        monkeypatch.setattr("sys.platform", "darwin")
        monkeypatch.setattr(m, "probe_vcl_dpi_scale", lambda ctx=None: 2.0)
        assert provider_icon_filename("openrouter", ctx=MagicMock()) == "openrouter_16.png"
        assert provider_icon_filename("nvidia", ctx=MagicMock()) == "nvidia_16.png"


class TestRecheckGrammarListener:
    def test_click_calls_recheck_helper(self) -> None:
        from plugin.chatbot.dialog_views import RecheckGrammarListener

        ctx = MagicMock()
        with patch(
            "plugin.writer.locale.grammar_proofread_cache.recheck_active_document_grammar"
        ) as recheck:
            RecheckGrammarListener(ctx).on_action_performed(MagicMock())
        recheck.assert_called_once_with(ctx)


def test_ppt_master_data_test_uses_modal_probe() -> None:
    """Settings → Python PPT-Master Test uses the modal probe dialog."""
    from plugin.chatbot.dialog_views import PptMasterDataTestListener

    order: list[str] = []
    fake_ctx = MagicMock()
    fake_dlg = MagicMock()
    probe_displays: list[str] = []

    captured_titles: list[str | None] = []

    class _FakeProgress:
        def __init__(self, ctx, parent_dlg=None):
            order.append("progress_ctor")
            assert parent_dlg is fake_dlg

        def run_modal_probe(self, probe_fn, *, title=None, **_kwargs):
            order.append("progress_run_modal")
            captured_titles.append(title)
            probe_fn(probe_displays.append, None)
            return True

    def fake_probe(raw, on_display, on_status=None):
        on_display("Data root: /tmp/skills/ppt-master\nSKILL.md: yes")
        if on_status:
            on_status("PPT-Master data root OK")
        return True, "ok"

    listener = PptMasterDataTestListener(fake_ctx, fake_dlg)
    with (
        patch("plugin.chatbot.dialog_views.get_optional", return_value=None),
        patch("plugin.chatbot.dialog_views.VenvProbeProgressDialog", _FakeProgress),
        patch("plugin.ppt_master.paths.probe_data_path_with_progress", side_effect=fake_probe),
    ):
        listener.on_action_performed(MagicMock())

    assert "progress_run_modal" in order
    assert any("SKILL.md" in text for text in probe_displays)
    assert captured_titles == ["PPT-Master"]


def test_download_audio_listener_appends_and_keeps_title() -> None:
    fake_ctx = MagicMock()
    fake_dlg = MagicMock()
    captured_calls: list[dict[str, object]] = []

    class _FakeProgress:
        def __init__(self, ctx, parent_dlg=None):
            assert parent_dlg is fake_dlg

        def run_modal_probe(self, probe_fn, *, title=None, append_log=False, **_kwargs):
            captured_calls.append({"title": title, "append_log": append_log})
            probe_fn(lambda _text: None, lambda _status: None)
            return True

    from plugin.chatbot.dialog_views import DownloadAudioListener

    order: list[str] = []

    def fake_download(_on_display, _on_status):
        order.append("download")

    def fake_hop(fn):
        order.append("hop")
        fn()

    def fake_ensure():
        order.append("ensure")

    def fake_invalidate():
        order.append("invalidate")

    listener = DownloadAudioListener(fake_ctx, fake_dlg)
    with (
        patch("plugin.chatbot.dialog_views.VenvProbeProgressDialog", _FakeProgress),
        patch("plugin.scripting.native_binaries.run_audio_download", side_effect=fake_download),
        patch("plugin.framework.queue_executor.main.call", side_effect=fake_hop),
        patch("plugin.scripting.native_binaries.ensure_native_binaries_on_path", side_effect=fake_ensure),
        patch("plugin.scripting.payload_codec.invalidate_host_cython_accelerator", side_effect=fake_invalidate),
    ):
        listener.on_action_performed(MagicMock())

    assert len(captured_calls) == 1
    assert captured_calls[0]["title"] == "Audio Library Download"
    assert captured_calls[0]["append_log"] is True
    assert order == ["download", "hop", "ensure", "invalidate"]


def test_download_audio_listener_skips_bind_when_download_raises() -> None:
    fake_ctx = MagicMock()
    fake_dlg = MagicMock()

    class _FakeProgress:
        def __init__(self, ctx, parent_dlg=None):
            assert parent_dlg is fake_dlg

        def run_modal_probe(self, probe_fn, *, title=None, append_log=False, **_kwargs):
            probe_fn(lambda _text: None, lambda _status: None)
            return True

    from plugin.chatbot.dialog_views import DownloadAudioListener

    def boom_download(*args, **kwargs):
        raise RuntimeError("download failed")

    def boom_bind(*args, **kwargs):
        raise AssertionError("bind should not be called")

    listener = DownloadAudioListener(fake_ctx, fake_dlg)
    with (
        patch("plugin.chatbot.dialog_views.VenvProbeProgressDialog", _FakeProgress),
        patch("plugin.scripting.native_binaries.run_audio_download", side_effect=boom_download),
        patch("plugin.framework.queue_executor.main.call", side_effect=boom_bind),
        patch("plugin.scripting.native_binaries.ensure_native_binaries_on_path", side_effect=boom_bind),
        patch("plugin.scripting.payload_codec.invalidate_host_cython_accelerator", side_effect=boom_bind),
    ):
        with pytest.raises(RuntimeError, match="download failed"):
            listener.on_action_performed(MagicMock())


def test_populate_fields_skips_one_missing_control() -> None:
    """One unknown control id must not abort the rest of the Settings fill.

    UNO getControl raises for a name that is not in the XDL. Returning None
    is not the only miss.
    """

    dlg = MagicMock()
    text_ctrl = MagicMock()

    def get_control(name: str):
        if name == "not_in_xdl":
            raise RuntimeError("no such control")
        if name == "text_model":
            return text_ctrl
        return None

    dlg.getControl.side_effect = get_control
    view = SettingsDialog(MagicMock())
    view._dlg = dlg

    with patch("plugin.chatbot.dialog_views.populate_combobox_with_lru") as mock_lru:
        view._populate_fields(
            [
                {"name": "not_in_xdl", "value": "x"},
                {"name": "text_model", "value": "llama3"},
            ],
            "http://localhost:11434",
        )
    mock_lru.assert_called_once()
    assert mock_lru.call_args.args[0] is text_ctrl


def test_extract_results_skips_control_that_raises() -> None:
    class _Text:
        def getText(self):
            return "hello"

    dlg = MagicMock()

    def get_control(name: str):
        if name == "not_in_xdl":
            raise RuntimeError("no such control")
        if name == "endpoint":
            return _Text()
        return None

    dlg.getControl.side_effect = get_control
    view = SettingsDialog(MagicMock())
    view._dlg = dlg
    result = view._extract_results([
        {"name": "not_in_xdl"},
        {"name": "endpoint"},
    ])
    assert result == {"endpoint": "hello"}


def test_populate_fields_text_model_does_not_fetch_remote() -> None:
    dlg = MagicMock()
    text_ctrl = MagicMock()
    dlg.getControl.side_effect = lambda name: text_ctrl if name == "text_model" else None
    view = SettingsDialog(MagicMock())
    view._dlg = dlg

    with patch("plugin.framework.client.requests.sync_request") as mock_sync:
        view._populate_fields(
            [{"name": "text_model", "value": "llama3"}],
            "http://localhost:11434",
        )
    mock_sync.assert_not_called()


def test_sync_api_key_keeps_typed_key_when_url_changes() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    combo = MagicMock()
    combo.getText.return_value = "https://api.groq.com/openai/v1"
    api = MagicMock()
    api.getText.return_value = "sk-pasted"

    def get_optional_side_effect(dlg, name):
        if name == "api_key":
            return api
        return None

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    listener._synced_endpoint = "https://api.groq.com/openai/v1"
    saved = {
        "https://api.groq.com/openai/v1": "sk-saved",
        "https://api.groq.com/openai/v1x": "sk-other",
    }

    with patch("plugin.chatbot.dialog_views.cached_api_key_for_endpoint", side_effect=lambda url: saved.get(url, "")), \
         patch("plugin.chatbot.dialog_views.api_key_field_text", side_effect=lambda url: saved.get(url, "")), \
         patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
         patch("plugin.chatbot.dialog_views.set_control_text") as mock_set, \
         patch("plugin.chatbot.dialog_views.get_control_text", return_value="sk-pasted"):
        combo.getText.return_value = "https://api.groq.com/openai/v1x"
        try:
            listener.textChanged(MagicMock())
        finally:
            # textChanged starts the real 1 s debounce Timer; left running, it
            # posts into main during a later test on this worker.
            listener.close()
    mock_set.assert_not_called()


def test_sync_api_key_preset_loads_saved_key() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    combo = MagicMock()
    combo.getText.return_value = "https://api.groq.com/openai/v1"
    combo.getItem.return_value = "https://api.together.xyz/v1"
    combo.setText.side_effect = lambda value: setattr(combo.getText, "return_value", value)
    api = MagicMock()

    def get_optional_side_effect(dlg, name):
        if name == "api_key":
            return api
        return None

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    listener._synced_endpoint = "https://api.groq.com/openai/v1"
    listener._apply_catalog = MagicMock()

    with patch("plugin.chatbot.dialog_views.api_key_field_text", side_effect=lambda url: "sk-together" if "together" in url else "sk-groq"), \
         patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", return_value=True), \
         patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
         patch("plugin.chatbot.dialog_views.set_control_text") as mock_set, \
         patch("plugin.chatbot.dialog_views.get_control_text", return_value="sk-pasted"):
        event = MagicMock()
        event.Selected = 0
        listener.itemStateChanged(event)
    mock_set.assert_called_once_with(api, "sk-together")


@pytest.mark.parametrize(
    ("ctrl_name", "initial_val", "lru_key"),
    [
        pytest.param("audio__stt_model", "whisper-1", "audio_model_lru", id="stt"),
        pytest.param("audio__tts_model", "", "tts_model_lru", id="tts"),
    ],
)
def test_populate_fields_wires_audio_model_lru(ctrl_name: str, initial_val: str, lru_key: str) -> None:
    dlg = MagicMock()
    ctrl = MagicMock()
    dlg.getControl.side_effect = lambda name: ctrl if name == ctrl_name else None

    view = SettingsDialog(MagicMock())
    view._dlg = dlg
    field_specs = [{"name": ctrl_name, "value": initial_val}]

    with patch("plugin.chatbot.dialog_views.populate_combobox_with_lru") as mock_lru:
        view._populate_fields(field_specs, "https://openrouter.ai/api")
        mock_lru.assert_called_once_with(
            ctrl, initial_val, lru_key, "https://openrouter.ai/api",
            api_key_override="",
        )


def test_apply_dropdowns_updates_tts_combobox() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    dlg = MagicMock()
    ctx = MagicMock()
    combo = MagicMock()
    listener = EndpointCombinedListener(dlg, ctx, combo)

    tts_ctrl = MagicMock()
    tts_ctrl.getText.return_value = ""

    def get_optional_side_effect(d, name):
        if name == "audio__tts_model":
            return tts_ctrl
        return None

    populate_calls = []

    def track_populate(ctrl, current, lru_key, endpoint, **kwargs):
        populate_calls.append({"lru_key": lru_key, "current": current, "remote_models": kwargs.get("remote_models")})

    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect):
        speech_ids = ["hexgrad/kokoro-82m", "microsoft/mai-voice-2"]
        with patch("plugin.framework.config.get_config", return_value=""), \
             patch("plugin.framework.config.get_current_endpoint", return_value="https://openrouter.ai/api"), \
             patch("plugin.chatbot.dialog_views.cached_tts_models", side_effect=lambda endpoint, api_key_override=None: list(speech_ids)), \
             patch("plugin.chatbot.dialog_views.populate_combobox_with_lru", side_effect=track_populate):
            listener._apply_dropdowns(
                "https://openrouter.ai/api",
                models=["openrouter/fusion"],
            )

    tts_calls = [c for c in populate_calls if c["lru_key"] == "tts_model_lru"]
    assert len(tts_calls) == 1
    assert tts_calls[0]["remote_models"] == speech_ids


def test_apply_dropdowns_together_speech_uses_serverless_catalog() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), MagicMock())
    tts_ctrl = MagicMock()
    tts_ctrl.getText.return_value = ""
    stt_ctrl = MagicMock()
    stt_ctrl.getText.return_value = ""

    def get_optional_side_effect(d, name):
        if name == "audio__tts_model":
            return tts_ctrl
        if name == "audio__stt_model":
            return stt_ctrl
        return None

    populate_calls = []

    def track_populate(ctrl, current, lru_key, endpoint, **kwargs):
        populate_calls.append({"lru_key": lru_key, "remote_models": kwargs.get("remote_models")})

    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
         patch("plugin.framework.config.get_current_endpoint", return_value="https://api.together.xyz"), \
         patch("plugin.chatbot.dialog_views.populate_combobox_with_lru", side_effect=track_populate), \
         patch("plugin.chatbot.dialog_views.fetch_available_tts_models", return_value=["should-not-be-used"]), \
         patch("plugin.chatbot.dialog_views.fetch_available_stt_models", return_value=["should-not-be-used"]):
        listener._apply_dropdowns(
            "https://api.together.xyz",
            models=["openai/gpt-oss-120b", "cartesia/sonic", "cartesia/sonic-4"],
        )

    by_key = {c["lru_key"]: c["remote_models"] for c in populate_calls}
    tts_ids = by_key["tts_model_lru"]
    stt_ids = by_key["audio_model_lru"]
    assert "openai/gpt-oss-120b" not in tts_ids
    assert "should-not-be-used" not in tts_ids
    for mid in (
        "hexgrad/Kokoro-82M",
        "cartesia/sonic",
        "cartesia/sonic-2",
        "cartesia/sonic-3",
        "canopylabs/orpheus-3b-0.1-ft",
        "cartesia/sonic-4",
    ):
        assert mid in tts_ids
    for mid in (
        "nvidia/parakeet-tdt-0.6b-v3",
        "openai/whisper-large-v3",
        "nvidia/nemotron-3-asr-streaming-0.6b",
        "nvidia/nemotron-3.5-asr-streaming-0.6b",
    ):
        assert mid in stt_ids
    assert "hexgrad/Kokoro-82M" not in stt_ids


def test_apply_dropdowns_openrouter_tts_lists_speech_models() -> None:
    """Settings TTS combo uses the speech-modality fetch, not the curated Kokoro id alone."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework.client import model_fetcher as cfg

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), MagicMock())
    tts_ctrl = MagicMock()
    tts_ctrl.getText.return_value = ""
    tts_ctrl.getItemCount.return_value = 0

    payload = {
        "data": [
            {
                "id": "hexgrad/kokoro-82m",
                "architecture": {"output_modalities": ["speech"]},
                "supported_voices": ["af_bella", {"id": "af_heart"}],
            },
            {
                "id": "x-ai/grok-voice-tts-1.0",
                "architecture": {"output_modalities": ["speech"]},
            },
            {
                "id": "microsoft/mai-voice-2",
                "architecture": {"output_modalities": ["speech"]},
            },
            {
                "id": "google/lyria-3-pro-preview",
                "architecture": {"output_modalities": ["audio"]},
            },
        ]
    }

    cfg._catalog_memos.clear()

    cfg._tts_supported_voices.clear()

    cfg._tts_response_format.clear()

    def get_optional_side_effect(d, name):
        if name in ("audio__tts_model", "tts_model"):
            return tts_ctrl
        return None

    def mock_get_config(key):
        if isinstance(key, str) and "lru" in key:
            return []
        return ""

    try:
        with patch("plugin.framework.client.model_fetcher.get_config", return_value=""), \
             patch("plugin.framework.client.model_fetcher.get_current_endpoint", return_value="https://openrouter.ai/api"), \
             patch("plugin.framework.client.requests.sync_request", return_value=payload) as mock_sync:
            # The modality GET belongs in the background fetch, which fills the cache.
            cfg.fetch_available_tts_models("https://openrouter.ai/api")
            assert any("output_modalities=speech" in call.args[0] for call in mock_sync.call_args_list)
            assert not any("output_modalities=audio" in call.args[0] for call in mock_sync.call_args_list)
            mock_sync.reset_mock()
        with patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
             patch("plugin.chatbot.dialog_views.get_config", side_effect=mock_get_config), \
             patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="https://openrouter.ai/api"), \
             patch("plugin.chatbot.config_ui_helpers.get_config", side_effect=mock_get_config), \
             patch("plugin.framework.client.model_fetcher.get_config", return_value=""), \
             patch("plugin.framework.client.model_fetcher.get_current_endpoint", return_value="https://openrouter.ai/api"), \
             patch("plugin.framework.client.requests.sync_request", return_value=payload) as mock_sync:
            listener._apply_dropdowns(
                "https://openrouter.ai/api",
                models=["openrouter/fusion"],
            )
            mock_sync.assert_not_called()
        items = list(tts_ctrl.addItems.call_args[0][0])
        assert "hexgrad/kokoro-82m" in items
        assert "x-ai/grok-voice-tts-1.0" in items
        assert "microsoft/mai-voice-2" in items
        assert "hexgrad/Kokoro-82M" not in items
        assert "google/lyria-3-pro-preview" not in items
        assert tts_ctrl.setText.call_args[0][0] == "hexgrad/kokoro-82m"
        assert cfg.cached_tts_supported_voices("hexgrad/Kokoro-82M") == ["af_bella", "af_heart"]
    finally:
        cfg._catalog_memos.clear()
        cfg._tts_supported_voices.clear()
        cfg._tts_response_format.clear()


def test_bg_fetch_together_warms_voices() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), MagicMock())
    listener._debounce_gen = 1

    with patch("plugin.chatbot.dialog_views.fetch_available_models", return_value=["cartesia/sonic"]), \
         patch("plugin.chatbot.dialog_views.fetch_available_image_models", return_value=[]), \
         patch("plugin.chatbot.dialog_views.fetch_available_tts_models", return_value=None), \
         patch("plugin.chatbot.dialog_views.fetch_available_stt_models", return_value=None), \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: None), \
         patch("plugin.chatbot.dialog_views.get_optional", return_value=None), \
         patch("plugin.chatbot.dialog_views.fetch_together_tts_voices") as mock_voices:
        listener._bg_fetch(1, "https://api.together.xyz")
        mock_voices.assert_called_once()
        assert mock_voices.call_args.args[0] == "https://api.together.xyz"
        mock_voices.reset_mock()
        listener._bg_fetch(1, "https://api.together.xyz", "cartesia/sonic-2")
        assert [call.kwargs.get("model_id") for call in mock_voices.call_args_list] == [
            "cartesia/sonic-2",
            None,
        ]
        mock_voices.reset_mock()
        listener._bg_fetch(1, "https://openrouter.ai/api", "cartesia/sonic-2")
        mock_voices.assert_not_called()


def test_warm_openrouter_catalog_does_not_http_until_test_connection() -> None:
    """A process that already has the lists must not GET again on Settings open."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener, TestConnectionListener
    from plugin.framework.client import model_fetcher as cfg

    endpoint = "https://openrouter.ai/api"
    key = "sk-warm-catalog"

    def body(url, **kwargs):
        if url.endswith("/images/models"):
            return {"data": [{"id": "google/gemini-2.5-flash-image"}]}
        if "output_modalities=speech" in url:
            return {"data": [{"id": "hexgrad/kokoro-82m", "architecture": {"output_modalities": ["speech"]}}]}
        if "output_modalities=transcription" in url:
            return {"data": [{"id": "openai/whisper-large-v3"}]}
        if url.endswith("/models"):
            return {"data": [{"id": "openrouter/fusion"}]}
        raise AssertionError(url)

    combo = MagicMock()
    combo.getText.return_value = endpoint
    api = MagicMock()
    api.getText.return_value = key

    def get_optional_side_effect(dlg, name):
        if name == "api_key":
            return api
        return None

    cfg.clear_settings_catalog_cache(endpoint, api_key_override=key)
    try:
        with patch("plugin.framework.client.requests.sync_request", side_effect=body) as mock_sync, \
             patch("plugin.framework.client.model_fetcher.get_config", return_value=""), \
             patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
             patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value=endpoint):
            cfg.fetch_available_models(endpoint, api_key_override=key)
            cfg.fetch_available_image_models(endpoint, api_key_override=key)
            cfg.fetch_available_tts_models(endpoint, api_key_override=key)
            cfg.fetch_available_stt_models(endpoint, api_key_override=key)
            assert cfg.settings_catalog_is_warm(endpoint, api_key_override=key)
            mock_sync.reset_mock()

            listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
            listener._schedule_debounced_models_fetch()
            mock_sync.assert_not_called()
            assert listener._timer is None

            rechecked = []
            orig_refresh = listener.force_catalog_refresh

            def force_refresh() -> None:
                rechecked.append(True)
                orig_refresh()

            listener.force_catalog_refresh = force_refresh

            with patch("plugin.chatbot.quick_setup.check_endpoint_connection", return_value=(True, "ok", [])), \
                 patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, **_kw: fn()), \
                 patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: None):
                TestConnectionListener(MagicMock(), MagicMock(), listener).on_action_performed(MagicMock())

            assert rechecked == [True]
            urls = [call.args[0] for call in mock_sync.call_args_list]
            assert any(url.endswith("/v1/models") for url in urls)
            assert any(url.endswith("/v1/images/models") for url in urls)
            assert any("output_modalities=speech" in url for url in urls)
            assert any("output_modalities=transcription" in url for url in urls)
    finally:
        cfg.clear_settings_catalog_cache(endpoint, api_key_override=key)
        cfg._catalog_memos.clear()
        cfg._tts_supported_voices.clear()
        cfg._tts_response_format.clear()


def test_close_cancels_catalog_fetch_that_has_not_started() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    combo = MagicMock()
    combo.getText.return_value = "https://openrouter.ai/api"
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    with patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", return_value=False), \
         patch("plugin.chatbot.dialog_views.fetch_available_models") as mock_fetch, \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: fn()):
        listener._schedule_debounced_models_fetch()
        timer = listener._timer
        try:
            assert timer is not None
            listener.close()
            timer.function()
            mock_fetch.assert_not_called()
        finally:
            if timer is not None:
                timer.cancel()


class _SyncTtsUiResult(NamedTuple):
    voice_ctrl: MagicMock
    voice_model: MagicMock
    model_ctrl: MagicMock
    set_enabled: MagicMock
    stored: dict[str, str]
    sync_request: MagicMock


def _run_sync_tts_ui(
    provider: str,
    model_id: str,
    visible_voice: str,
    *,
    endpoint: str | None = None,
    stored: dict[str, str] | None = None,
    config_fn=None,
    cached_voices: dict[str, list[str]] | None = None,
) -> _SyncTtsUiResult:
    """Run ``sync_tts_ui`` with mocked controls and clean TTS catalog caches."""
    from plugin.chatbot.dialog_views import sync_tts_ui
    from plugin.framework.client import model_fetcher as cfg

    dlg = MagicMock()
    prov_ctrl = MagicMock()
    prov_ctrl.getText.return_value = provider
    model_ctrl = MagicMock()
    model_ctrl.getText.return_value = model_id
    voice_ctrl = MagicMock()
    voice_model = MagicMock()
    voice_model.StringItemList = ()
    voice_ctrl.getModel.return_value = voice_model
    voice_ctrl.getText.return_value = visible_voice
    endpoint_ctrl = MagicMock()
    if endpoint is not None:
        endpoint_ctrl.getText.return_value = endpoint

    def get_optional_side_effect(d, name):
        del d
        if name == "audio__tts_provider":
            return prov_ctrl
        if name in ("audio__tts_model", "tts_model"):
            return model_ctrl
        if name == "audio__tts_voice":
            return voice_ctrl
        if endpoint is not None and name == "endpoint":
            return endpoint_ctrl
        return None

    stored_map: dict[str, str] = {} if stored is None else stored
    cfg_reader = config_fn if config_fn is not None else (lambda key, default=None: stored_map.get(key, default))

    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()
    if cached_voices:
        for mid, voices in cached_voices.items():
            cfg.remember_tts_supported_voices(mid, voices)
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
         patch("plugin.chatbot.dialog_views.set_control_enabled") as mock_set_enabled, \
         patch("plugin.framework.client.requests.sync_request") as mock_sync, \
         patch("plugin.framework.config.save", side_effect=lambda k, v, **kwargs: stored_map.__setitem__(k, v)), \
         patch("plugin.chatbot.dialog_views.get_config", side_effect=cfg_reader):
        sync_tts_ui(dlg)
    return _SyncTtsUiResult(
        voice_ctrl=voice_ctrl,
        voice_model=voice_model,
        model_ctrl=model_ctrl,
        set_enabled=mock_set_enabled,
        stored=stored_map,
        sync_request=mock_sync,
    )


@pytest.fixture
def clear_tts_caches():
    from plugin.framework.client import model_fetcher as cfg

    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()
    yield
    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()


def test_tts_settings_listener_together_cache_miss_does_not_http(clear_tts_caches: Any) -> None:
    """Opening Speech with a cold Together voice cache must not GET /v1/voices."""
    del clear_tts_caches
    r = _run_sync_tts_ui(
        "Current Chat Endpoint (/audio/speech)",
        "cartesia/sonic-2",
        "alloy",
        endpoint="Together AI",
        config_fn=lambda _k, _d=None: "",
    )
    r.sync_request.assert_not_called()
    r.voice_ctrl.setText.assert_not_called()


def test_tts_settings_listener_together_voices_replace_alloy(clear_tts_caches: Any) -> None:
    """A cached Together voice list replaces alloy. sync_ui does not HTTP."""
    del clear_tts_caches
    from plugin.framework.client import model_fetcher as cfg

    r = _run_sync_tts_ui(
        "Current Chat Endpoint (/audio/speech)",
        "cartesia/sonic-2",
        "alloy",
        endpoint="Together AI",
        config_fn=lambda _k, _d=None: "",
        cached_voices={"cartesia/sonic-2": ["voice-uuid-2", "voice-uuid-1"]},
    )
    r.sync_request.assert_not_called()
    # API order is uuid-2 then uuid-1. The combo sorts labels; the cache does not.
    assert list(r.voice_model.StringItemList) == ["voice-uuid-1", "voice-uuid-2"]
    assert r.voice_ctrl.setText.call_args[0][0] == "voice-uuid-1"
    # Opening Settings shows the fallback. It must not repair the saved voice.
    assert "audio.tts_voice_together" not in r.stored
    assert cfg.cached_tts_supported_voices("cartesia/sonic-2") == ["voice-uuid-2", "voice-uuid-1"]


def test_tts_settings_listener_sync(clear_tts_caches: Any):
    del clear_tts_caches

    # sync_ui reads tts_service.get_config; return the schema default so a developer
    # profile (e.g. af_bella) cannot change which Kokoro voice this test expects.
    def _cfg(key, default=None):
        del default
        if key == "audio.tts_voice_kokoro":
            return "af_sky"
        return ""

    r = _run_sync_tts_ui("Kokoro (Local Neural, ONNX CPU)", "", "", config_fn=_cfg)
    # Model combobox is disabled for non-endpoint providers.
    r.set_enabled.assert_called_once_with(r.model_ctrl, False)
    # Voice list uses display labels rather than raw IDs.
    assert "US Female - Bella" in r.voice_model.StringItemList
    assert all("af_bella" not in label for label in r.voice_model.StringItemList)
    assert r.voice_ctrl.setText.call_args[0][0] == "US Female - Sky"


def test_tts_settings_listener_promotes_raw_voice_id_to_catalog_label(clear_tts_caches: Any):
    del clear_tts_caches

    def _cfg(key, default=None):
        if key == "audio.tts_voice_piper":
            return "de_DE-thorsten-medium"
        return default

    r = _run_sync_tts_ui("Piper (Local Fast Neural, CPU)", "", "de_DE-thorsten-medium", config_fn=_cfg)
    r.voice_ctrl.setText.assert_called_once()
    assert "Thorsten" in r.voice_ctrl.setText.call_args[0][0]


def test_tts_settings_listener_uses_cached_openrouter_voices(clear_tts_caches: Any):
    del clear_tts_caches
    model_id = "google/gemini-2.5-flash-preview-tts"
    r = _run_sync_tts_ui(
        "LLM Endpoint",
        model_id,
        "alloy (OpenAI Neutral)",
        cached_voices={model_id: ["Zephyr", "Puck", "Kore"]},
    )
    assert list(r.voice_model.StringItemList) == ["Kore", "Puck", "Zephyr"]
    assert r.voice_ctrl.setText.call_args[0][0] == "Kore"
    assert "audio.tts_voice_openrouter" not in r.stored
    assert "audio.tts_voice" not in r.stored


def test_tts_settings_listener_prefers_aoede_for_gemini(clear_tts_caches: Any):
    """Settings fallback matches speak: Aoede for Gemini, else the sorted first id."""
    del clear_tts_caches
    gemini = "google/gemini-2.5-flash-preview-tts"
    grok = "x-ai/grok-voice-tts-1.0"

    def sync(model_id: str, visible: str, stored_voice: str, voices: list[str] | None = None) -> tuple[str, dict[str, str], tuple[str, ...]]:
        vlist = ["Zephyr", "Achernar", "Aoede"] if voices is None else voices
        r = _run_sync_tts_ui(
            "LLM Endpoint",
            model_id,
            visible,
            stored={"audio.tts_voice_openrouter": stored_voice},
            cached_voices={gemini: vlist, grok: vlist},
        )
        shown = r.voice_ctrl.setText.call_args[0][0] if r.voice_ctrl.setText.called else visible
        return shown, r.stored, tuple(r.voice_model.StringItemList)

    shown, stored, labels = sync(gemini, "alloy (OpenAI Neutral)", "alloy")
    assert shown == "Aoede"
    # Combo shows Aoede. Disk stays alloy until OK.
    assert stored.get("audio.tts_voice_openrouter") == "alloy"
    # Preference picks Aoede; the combo stays in label order.
    assert labels == ("Achernar", "Aoede", "Zephyr")

    shown, stored, labels = sync(grok, "alloy (OpenAI Neutral)", "alloy")
    assert shown == "Achernar"
    assert stored.get("audio.tts_voice_openrouter") == "alloy"

    # Visible in-list voice wins over Aoede in the combo, not on disk.
    shown, stored, labels = sync(gemini, "Zephyr", "alloy")
    assert shown == "Zephyr"
    assert stored.get("audio.tts_voice_openrouter") == "alloy"

    # Empty combo: saved in-list id wins, including a saved Aoede.
    shown, stored, labels = sync(gemini, "", "Aoede")
    assert shown == "Aoede"
    assert stored.get("audio.tts_voice_openrouter") == "Aoede"
    shown, stored, labels = sync(gemini, "", "Zephyr")
    assert shown == "Zephyr"
    assert stored.get("audio.tts_voice_openrouter") == "Zephyr"

    shown, stored, labels = sync(gemini, "alloy", "", voices=["Zephyr", "Puck", "Kore"])
    assert shown == "Kore"
    assert stored.get("audio.tts_voice_openrouter", "") == ""

    shown, stored, labels = sync("google/Gemini-2.5-flash-preview-tts", "alloy", "alloy", voices=["Puck", "aoede"])
    assert shown == "aoede"
    assert stored.get("audio.tts_voice_openrouter") == "alloy"


def test_tts_settings_listener_keeps_voice_when_remote_list_is_sorted(clear_tts_caches: Any):
    """Re-sorting the endpoint combo must not replace a voice that is still listed."""
    del clear_tts_caches
    model_id = "google/gemini-2.5-flash-preview-tts"
    r = _run_sync_tts_ui(
        "LLM Endpoint",
        model_id,
        "Puck",
        stored={"audio.tts_voice_openrouter": "Puck"},
        cached_voices={model_id: ["Zephyr", "Puck", "Kore"]},
    )
    assert list(r.voice_model.StringItemList) == ["Kore", "Puck", "Zephyr"]
    r.voice_ctrl.setText.assert_not_called()
    assert r.stored.get("audio.tts_voice_openrouter") == "Puck"

def test_tts_test_voice_progress_uses_modeless_box_not_msgbox():
    from plugin.chatbot.dialog_views import TtsTestVoiceListener, _TtsTestStatusSink

    listener = TtsTestVoiceListener(MagicMock(), MagicMock())
    sink = _TtsTestStatusSink(listener)
    box = MagicMock()
    box._closed = False

    with patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **k: fn(*a, **k)), \
         patch.object(listener, "_show_progress") as show, \
         patch.object(listener, "_close_progress") as close, \
         patch("plugin.chatbot.dialog_views.msgbox") as mock_msgbox:
        sink.progress("Downloading Piper voice Alba…")
        sink.clear()
        sink("Speech request failed (400): bad format")

    show.assert_called_once_with("Downloading Piper voice Alba…")
    assert close.call_count >= 1
    mock_msgbox.assert_called_once()
    assert "bad format" in mock_msgbox.call_args[0][2]


def test_tts_test_voice_status_shows_http_body():

    from plugin.chatbot.dialog_views import TtsTestVoiceListener

    listener = TtsTestVoiceListener(MagicMock(), MagicMock())

    def _speak(*args, **kwargs):
        del args
        kwargs["on_status"]("Speech request failed (400): response_format must be pcm")

    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=_tts_test_controls()), \
         patch("plugin.chatbot.dialog_views.is_checkbox_control", return_value=True), \
         patch("plugin.chatbot.dialog_views.get_checkbox_state", return_value=1), \
         patch("plugin.audio.tts_voices.tts_test_sample", return_value="Hello"), \
         patch("plugin.audio.tts_service.speak_text_async", side_effect=_speak), \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs)), \
         patch("plugin.chatbot.dialog_views.msgbox") as mock_msgbox:
        listener.on_action_performed(None)

    mock_msgbox.assert_called_once()
    assert "response_format must be pcm" in mock_msgbox.call_args[0][2]


def _tts_test_controls(*, enabled: int = 1, voice: str = "jf_alpha (Kokoro JP Female - Alpha)"):
    enabled_ctrl = MagicMock()
    enabled_ctrl.getState.return_value = enabled
    enabled_ctrl.supportsService.return_value = True
    prov_ctrl = MagicMock()
    prov_ctrl.getText.return_value = "Kokoro (Local Neural, ONNX CPU)"
    model_ctrl = MagicMock()
    model_ctrl.getText.return_value = "hexgrad/Kokoro-82M"
    voice_ctrl = MagicMock()
    voice_ctrl.getText.return_value = voice
    speed_ctrl = MagicMock()
    speed_ctrl.getText.return_value = "1.25x"

    def get_optional_side_effect(dlg, name):
        del dlg
        if name == "audio__tts_enabled":
            return enabled_ctrl
        if name == "audio__tts_provider":
            return prov_ctrl
        if name in ("audio__tts_model", "tts_model"):
            return model_ctrl
        if name == "audio__tts_voice":
            return voice_ctrl
        if name == "audio__tts_speed":
            return speed_ctrl
        return None

    return get_optional_side_effect


def test_tts_test_voice_listener_speaks_localized_sample():
    from plugin.chatbot.dialog_views import TtsTestVoiceListener

    listener = TtsTestVoiceListener(MagicMock(), MagicMock())
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=_tts_test_controls()), \
         patch("plugin.chatbot.dialog_views.is_checkbox_control", return_value=True), \
         patch("plugin.chatbot.dialog_views.get_checkbox_state", return_value=1), \
         patch("plugin.audio.tts_voices.tts_test_sample", return_value="こんにちは、WriterAgent です。"), \
         patch("plugin.audio.tts_service.speak_text_async") as mock_speak, \
         patch("plugin.chatbot.dialog_views.msgbox") as mock_msgbox:
        listener.on_action_performed(None)

    mock_msgbox.assert_not_called()
    mock_speak.assert_called_once()
    args, kwargs = mock_speak.call_args
    assert args[0] == "こんにちは、WriterAgent です。"
    assert kwargs["provider"] == "Kokoro (Local Neural, ONNX CPU)"
    assert kwargs["model"] == "hexgrad/Kokoro-82M"
    assert kwargs["voice"] == "jf_alpha"
    assert kwargs["speed"] == 1.25
    assert kwargs["enabled"] is True
    assert "lang" not in kwargs
    assert kwargs["on_status"] is not None


def test_tts_test_voice_resolves_parenthetical_to_voice_id():
    from plugin.chatbot.dialog_views import TtsTestVoiceListener

    listener = TtsTestVoiceListener(MagicMock(), MagicMock())
    controls = _tts_test_controls(voice="Japanese Female - Alpha")
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=controls), \
         patch("plugin.chatbot.dialog_views.is_checkbox_control", return_value=True), \
         patch("plugin.chatbot.dialog_views.get_checkbox_state", return_value=1), \
         patch("plugin.audio.tts_voices.tts_test_sample", return_value="Hello"), \
         patch("plugin.audio.tts_service.speak_text_async") as mock_speak, \
         patch("plugin.chatbot.dialog_views.msgbox"):
        listener.on_action_performed(None)

    assert mock_speak.call_args.kwargs["voice"] == "jf_alpha"


def test_tts_test_voice_listener_disabled_does_not_speak():
    from plugin.chatbot.dialog_views import TtsTestVoiceListener

    listener = TtsTestVoiceListener(MagicMock(), MagicMock())
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=_tts_test_controls(enabled=0)), \
         patch("plugin.chatbot.dialog_views.is_checkbox_control", return_value=True), \
         patch("plugin.chatbot.dialog_views.get_checkbox_state", return_value=0), \
         patch("plugin.audio.tts_service.speak_text_async") as mock_speak, \
         patch("plugin.chatbot.dialog_views.msgbox") as mock_msgbox:
        listener.on_action_performed(None)

    mock_speak.assert_not_called()
    mock_msgbox.assert_called_once()
    assert "Speech output is off" in mock_msgbox.call_args[0][2]


def test_stale_tts_test_complete_does_not_close_newer_progress_box():
    from plugin.chatbot.dialog_views import TtsTestVoiceListener

    listener = TtsTestVoiceListener(MagicMock(), MagicMock())
    completes: list[Any] = []

    def _speak(*_args: Any, **kwargs: Any) -> None:
        completes.append(kwargs["on_complete"])

    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=_tts_test_controls()), \
         patch("plugin.chatbot.dialog_views.is_checkbox_control", return_value=True), \
         patch("plugin.chatbot.dialog_views.get_checkbox_state", return_value=1), \
         patch("plugin.audio.tts_voices.tts_test_sample", return_value="Hello"), \
         patch("plugin.audio.tts_service.speak_text_async", side_effect=_speak), \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs)), \
         patch.object(listener, "_close_progress") as close:
        listener.on_action_performed(None)
        listener.on_action_performed(None)
        completes[0]()
        close.assert_not_called()
        completes[1]()
        close.assert_called_once()


def test_tts_test_voice_listener_speak_error_stays_in_dialog():
    from plugin.chatbot.dialog_views import TtsTestVoiceListener

    listener = TtsTestVoiceListener(MagicMock(), MagicMock())
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=_tts_test_controls()), \
         patch("plugin.chatbot.dialog_views.is_checkbox_control", return_value=True), \
         patch("plugin.chatbot.dialog_views.get_checkbox_state", return_value=1), \
         patch("plugin.audio.tts_voices.tts_test_sample", return_value="Hello"), \
         patch("plugin.audio.tts_service.speak_text_async", side_effect=RuntimeError("no audio")), \
         patch("plugin.chatbot.dialog_views.msgbox") as mock_msgbox:
        listener.on_action_performed(None)

    mock_msgbox.assert_called_once()
    assert mock_msgbox.call_args[0][2] == "Could not play the voice sample."


def test_voice_combo_change_does_not_write_config_until_ok():
    """Changing the voice combo must not touch writeragent.json. OK does."""
    from plugin.chatbot.dialog_views import sync_tts_ui
    from plugin.chatbot.settings_dialog import apply_settings_result

    dlg = MagicMock()
    prov_ctrl = MagicMock()
    prov_ctrl.getText.return_value = "Piper (Local Fast Neural, CPU)"
    model_ctrl = MagicMock()
    model_ctrl.getText.return_value = ""
    voice_ctrl = MagicMock()
    voice_ctrl.getText.return_value = "US English Female - Amy"

    def get_optional_side_effect(d, name):
        if name == "audio__tts_provider":
            return prov_ctrl
        if name in ("audio__tts_model", "tts_model"):
            return model_ctrl
        if name == "audio__tts_voice":
            return voice_ctrl
        return None

    stored: dict[str, str] = {}
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
         patch("plugin.framework.config.save", side_effect=lambda k, v, **kwargs: stored.__setitem__(k, v)):
        sync_tts_ui(dlg)
    assert "audio.tts_voice" not in stored
    assert "audio.tts_voice_piper" not in stored

    specs = [
        {
            "name": "audio__tts_provider",
            "options": [{"value": "piper", "label": "Piper (Local Fast Neural, CPU)"}],
        },
        {"name": "audio__tts_voice"},
    ]
    saved: dict[str, str] = {}
    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=lambda values: saved.update(values)) as batch, \
         patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"), \
         patch("plugin.framework.config.save") as tts_set:
        apply_settings_result(MagicMock(), {
            "audio__tts_provider": "Piper (Local Fast Neural, CPU)",
            "audio__tts_voice": "US English Female - Amy",
        })
    tts_set.assert_not_called()
    batch.assert_called_once()
    assert saved.get("audio.tts_voice_piper") == "en_US-amy-medium"
    assert saved.get("audio.tts_voice") == "en_US-amy-medium"


def test_extract_results_skips_missing_control_and_reads_checkbox_bool():
    """Fields without an XDL control are omitted; otherwise OK would overwrite schema defaults with empty strings."""

    class _Text:
        def getText(self):
            return "hello"

    class _Box:
        def supportsService(self, name):
            return False

        def getState(self):
            return 1

    controls = {
        "endpoint": _Text(),
        "image_auto_gallery": _Box(),
    }
    view = SettingsDialog(MagicMock())
    dlg = MagicMock()
    dlg.getControl.side_effect = lambda name: controls.get(name)
    view._dlg = dlg
    result = view._extract_results([
        {"name": "endpoint"},
        {"name": "image_auto_gallery", "type": "bool"},
        {"name": "text_analytics_sentiment_model"},
    ])
    assert result["endpoint"] == "hello"
    assert result["image_auto_gallery"] is True
    assert "text_analytics_sentiment_model" not in result


def test_stt_settings_listener_enables_one_model_control() -> None:
    """Endpoint enables Audio Model; Local Whisper enables Local Model.

    Visibility is not toggled: setVisible on a Speech-step control paints it
    onto General (API Key's row) while Settings is open.
    """
    from plugin.chatbot.dialog_views import sync_stt_ui

    dlg = MagicMock()
    prov = MagicMock()
    endpoint_model = MagicMock()
    local_model = MagicMock()
    endpoint_label = MagicMock()
    local_label = MagicMock()
    controls = {
        "audio__stt_provider": prov,
        "audio__stt_model": endpoint_model,
        "audio__stt_local_model": local_model,
        "label_audio__stt_model": endpoint_label,
        "label_audio__stt_local_model": local_label,
    }

    def get_optional_side_effect(d, name):
        del d
        return controls.get(name)

    enabled: dict[object, bool] = {}

    def set_enabled(ctrl, flag):
        enabled[ctrl] = flag

    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
         patch("plugin.chatbot.dialog_views.set_control_enabled", side_effect=set_enabled):
        prov.getText.return_value = "LLM Endpoint"
        sync_stt_ui(dlg)
        assert enabled[endpoint_model] is True
        assert enabled[endpoint_label] is True
        assert enabled[local_model] is False
        assert enabled[local_label] is False
        endpoint_model.setVisible.assert_not_called()
        local_model.setVisible.assert_not_called()

        prov.getText.return_value = "Local Whisper (faster-whisper)"
        sync_stt_ui(dlg)
        assert enabled[local_model] is True
        assert enabled[local_label] is True
        assert enabled[endpoint_model] is False
        assert enabled[endpoint_label] is False


def test_acp_model_field_enabled_only_for_acp_backend() -> None:
    """ACP Model is enabled only when Backend resolves to an ACP backend."""
    from plugin.chatbot.dialog_views import sync_acp_model_ui

    dlg = MagicMock()
    backend_ctrl = MagicMock()
    model_ctrl = MagicMock()
    model_label = MagicMock()
    controls = {
        "agent_backend__backend_id": backend_ctrl,
        "agent_backend__model": model_ctrl,
        "label_agent_backend__model": model_label,
    }

    def get_optional_side_effect(d, name):
        del d
        return controls.get(name)

    enabled: dict[object, bool] = {}

    def set_enabled(ctrl, flag):
        enabled[ctrl] = flag

    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
         patch("plugin.chatbot.dialog_views.set_control_enabled", side_effect=set_enabled):
        backend_ctrl.getText.return_value = "Built-in"
        sync_acp_model_ui(dlg)
        assert enabled[model_ctrl] is False
        assert enabled[model_label] is False

        backend_ctrl.getText.return_value = "Antigravity"
        sync_acp_model_ui(dlg)
        assert enabled[model_ctrl] is True
        assert enabled[model_label] is True

        backend_ctrl.getText.return_value = "HERMES"
        sync_acp_model_ui(dlg)
        assert enabled[model_ctrl] is True
        assert enabled[model_label] is True

        backend_ctrl.getText.return_value = "Ant"
        sync_acp_model_ui(dlg)
        assert enabled[model_ctrl] is False
        assert enabled[model_label] is False
        model_ctrl.setVisible.assert_not_called()
        model_label.setVisible.assert_not_called()


def test_api_key_keystroke_does_not_write_and_warm_open_does_not_fetch():
    """Typing the API key must not save it. A catalog already in memory is not fetched again.

    Test Connection still clears that memo and fetches.
    """
    from plugin.chatbot.dialog_views import ApiKeyTextListener, EndpointCombinedListener
    from plugin.framework.client import model_fetcher as cfg

    endpoint = "http://127.0.0.1:11434"
    key = "sk-typed"
    combo = MagicMock()
    combo.getText.return_value = endpoint
    api = MagicMock()
    api.getText.return_value = key

    def get_optional_side_effect(dlg, name):
        del dlg
        if name == "api_key":
            return api
        return None

    cfg.clear_settings_catalog_cache(endpoint, api_key_override=key)
    listener = None
    try:
        with patch("plugin.framework.client.requests.sync_request", return_value={"data": [{"id": "llama3"}]}) as mock_sync, \
             patch("plugin.framework.client.model_fetcher.get_config", return_value=""):
            cfg.fetch_available_models(endpoint, api_key_override=key)
            assert cfg.settings_catalog_is_warm(endpoint, api_key_override=key)
            mock_sync.reset_mock()

            listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
            fetches: list[str] = []
            with patch("plugin.chatbot.dialog_views.fetch_available_models", side_effect=lambda *args, **kwargs: fetches.append("fetch") or ["llama3"]), \
                 patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect), \
                 patch("plugin.chatbot.dialog_views.set_control_text") as mock_set, \
                 patch("plugin.chatbot.dialog_views.get_control_text", return_value=key), \
                 patch("plugin.framework.config.save") as save:
                listener._schedule_debounced_models_fetch()
                ApiKeyTextListener(listener).textChanged(MagicMock())
                listener.textChanged(MagicMock())
                assert fetches == []
                mock_sync.assert_not_called()
                save.assert_not_called()
                mock_set.assert_not_called()

                with patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, name=None: fn()), \
                     patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: None):
                    listener.force_catalog_refresh()
                assert fetches
                mock_sync.assert_not_called()
    finally:
        if listener is not None and listener._timer is not None:
            listener._timer.cancel()
        cfg.clear_settings_catalog_cache(endpoint, api_key_override=key)


def test_bg_fetch_receives_typed_api_key():
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    combo = MagicMock()
    combo.getText.return_value = "https://api.openai.com/v1"
    combo.getItem.return_value = "https://api.openai.com/v1"
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    listener._api_key_override = MagicMock(return_value="typed-key")
    listener._sync_api_key = MagicMock()
    listener._apply_dropdowns = MagicMock()

    with patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, name=None: fn()), \
         patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", return_value=False), \
         patch.object(listener, "_bg_fetch") as mock_bg_fetch:
        listener.force_catalog_refresh()
        assert mock_bg_fetch.call_count == 1
        args, kwargs = mock_bg_fetch.call_args
        assert args[1] == "https://api.openai.com"
        assert args[3] == "typed-key"

        mock_bg_fetch.reset_mock()
        event = MagicMock()
        event.Selected = 0
        listener.itemStateChanged(event)
        assert mock_bg_fetch.call_count == 1
        args, kwargs = mock_bg_fetch.call_args
        assert args[1] == "https://api.openai.com"
        assert args[3] == "typed-key"


def test_settings_hf_button_uses_router():
    dialog = SettingsDialog.__new__(SettingsDialog)
    dialog._dlg = MagicMock()
    dialog._ctx = MagicMock()
    seen: list[str] = []

    def _capture(_ctx, _dlg, endpoint_url, _signup, **_kw):
        seen.append(endpoint_url)
        return MagicMock()

    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _dlg, name: MagicMock() if name == "btn_hf" else None),
        patch("plugin.chatbot.dialog_views.ProviderStarterListener", side_effect=_capture),
        patch("plugin.chatbot.dialog_views.apply_provider_button_icon"),
        patch("plugin.chatbot.dialog_views.setup_module_tabs"),
    ):
        dialog._setup_tabs()
    assert seen == ["https://router.huggingface.co/v1"]


def test_settings_starter_buttons_read_urls_from_endpoint_presets():
    """All four Settings starter buttons resolve their endpoint URL from ENDPOINT_PRESETS."""
    dialog = SettingsDialog.__new__(SettingsDialog)
    dialog._dlg = MagicMock()
    dialog._ctx = MagicMock()
    button_names = ("btn_openrouter", "btn_together", "btn_hf", "btn_nvidia")

    def _wire(presets):
        controls = {name: MagicMock() for name in button_names}

        def _capture(_ctx, _dlg, endpoint_url, _signup, **_kw):
            listener = MagicMock()
            listener.endpoint_url = endpoint_url
            return listener

        with (
            patch("plugin.chatbot.dialog_views.ENDPOINT_PRESETS", presets),
            patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _dlg, name: controls.get(name)),
            patch("plugin.chatbot.dialog_views.ProviderStarterListener", side_effect=_capture),
            patch("plugin.chatbot.dialog_views.apply_provider_button_icon"),
            patch("plugin.chatbot.dialog_views.setup_module_tabs"),
        ):
            dialog._setup_tabs()

        wired: dict[str, str] = {}
        for name, ctrl in controls.items():
            ctrl.addActionListener.assert_called_once()
            wired[name] = ctrl.addActionListener.call_args[0][0].endpoint_url
        return wired

    real_urls = dict(ENDPOINT_PRESETS)
    assert _wire(ENDPOINT_PRESETS) == {
        "btn_openrouter": real_urls["OpenRouter"],
        "btn_together": real_urls["Together AI"],
        "btn_hf": real_urls["Hugging Face"],
        "btn_nvidia": real_urls["NVIDIA NIM"],
    }

    sentinel_presets = [
        ("OpenRouter", "https://sentinel.example/openrouter"),
        ("Together AI", "https://sentinel.example/together"),
        ("Hugging Face", "https://sentinel.example/hf"),
        ("NVIDIA NIM", "https://sentinel.example/nvidia"),
    ]
    assert _wire(sentinel_presets) == {
        "btn_openrouter": "https://sentinel.example/openrouter",
        "btn_together": "https://sentinel.example/together",
        "btn_hf": "https://sentinel.example/hf",
        "btn_nvidia": "https://sentinel.example/nvidia",
    }


def test_settings_cleanup_detaches_each_listener_and_disposes():
    ctx = MagicMock()
    dialog = SettingsDialog(ctx)
    dlg = MagicMock()
    dialog._dlg = dlg

    endpoint_listener = MagicMock()
    dialog._endpoint_listener = endpoint_listener

    ctrl1 = MagicMock()
    listener1 = MagicMock()
    ctrl2 = MagicMock()
    listener2 = MagicMock()
    dialog._attached = [
        (ctrl1, "removeActionListener", listener1),
        (ctrl2, "removeTextListener", listener2),
    ]

    dialog._cleanup()

    endpoint_listener.close.assert_called_once()

    ctrl1.removeActionListener.assert_called_once_with(listener1)
    ctrl2.removeTextListener.assert_called_once_with(listener2)
    dlg.dispose.assert_called_once()


def test_settings_cleanup_missing_control_still_clears_listener():
    ctx = MagicMock()
    dialog = SettingsDialog(ctx)
    dlg = MagicMock()
    dialog._dlg = dlg
    dialog._attached = []

    dialog._cleanup()

    dlg.dispose.assert_called_once()


def test_settings_cleanup_without_dialog_leaves_listeners():
    ctx = MagicMock()
    dialog = SettingsDialog(ctx)
    dialog._dlg = None

    ctrl = MagicMock()
    listener = MagicMock()
    dialog._attached = [(ctrl, "removeActionListener", listener)]

    dialog._cleanup()

    ctrl.removeActionListener.assert_not_called()


def test_settings_cleanup_does_not_swallow_remove_failure():
    ctx = MagicMock()
    dialog = SettingsDialog(ctx)
    dlg = MagicMock()
    dialog._dlg = dlg

    venv_btn = MagicMock()
    venv_btn.removeActionListener.side_effect = RuntimeError("Removal failed")
    dialog._attached = [(venv_btn, "removeActionListener", MagicMock())]

    with pytest.raises(RuntimeError, match="Removal failed"):
        dialog._cleanup()

    dlg.dispose.assert_not_called()


def test_settings_cleanup_disposed_control_still_detaches_others_and_disposes():
    ctx = MagicMock()
    dialog = SettingsDialog(ctx)
    dlg = MagicMock()
    dialog._dlg = dlg

    ctrl1 = MagicMock()
    ctrl1.removeActionListener.side_effect = DisposedException("Control already disposed")
    listener1 = MagicMock()

    other_ctrl = MagicMock()
    listener2 = MagicMock()

    dialog._attached = [
        (ctrl1, "removeActionListener", listener1),
        (other_ctrl, "removeActionListener", listener2),
    ]

    with patch("plugin.chatbot.dialog_views.clear_active_settings_dialog") as mock_clear:
        dialog._cleanup()

    other_ctrl.removeActionListener.assert_called_once_with(listener2)
    mock_clear.assert_called_once_with(dlg)
    dlg.dispose.assert_called_once()


def test_settings_show_preserves_original_exception_when_cleanup_hits_disposed_control():
    class UncaughtFatalError(BaseException):
        pass

    dlg = MagicMock()
    dlg.getControl.side_effect = DisposedException("Disposed during cleanup")

    ctx = MagicMock()
    view = SettingsDialog(ctx)

    with (
        patch.object(view, "_create_dialog"),
        patch.object(view, "_setup_tabs"),
        patch.object(view, "_populate_fields", side_effect=UncaughtFatalError("fatal")),
        patch("plugin.chatbot.dialog_views.set_active_settings_dialog"),
        patch("plugin.chatbot.dialog_views.clear_active_settings_dialog"),
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=[]),
        patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="https://api.test"),
    ):
        view._dlg = dlg
        with pytest.raises(UncaughtFatalError, match="fatal"):
            view.show()

    dlg.dispose.assert_called_once()


def test_settings_ok_makes_mcp_servers_list_tools_again():
    from plugin.mcp_client import client as mcp_client

    dlg = MagicMock()
    dlg.execute.return_value = 1
    ctx = MagicMock()
    view = SettingsDialog(ctx)
    view._dlg = dlg
    extracted = {"mcp_client__name": "home"}

    mcp_client._connections["home"] = mcp_client.McpServerConnection({"name": "home", "url": "http://127.0.0.1:9/mcp"})
    try:
        with (
            patch.object(view, "_create_dialog"),
            patch.object(view, "_setup_tabs"),
            patch.object(view, "_populate_fields"),
            patch.object(view, "_schedule_initial_models_fetch"),
            patch.object(view, "_apply_sqlite_restrictions"),
            patch.object(view, "_cleanup"),
            patch.object(view, "_extract_results", return_value=extracted),
            patch("plugin.chatbot.dialog_views.set_active_settings_dialog"),
            patch("plugin.chatbot.dialog_views.init_logging"),
            patch("plugin.chatbot.dialog_views.get_optional", return_value=None),
            patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="https://api.test"),
            patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=[]),
            patch("plugin.chatbot.settings_dialog.apply_settings_result"),
            patch("plugin.mcp_client.settings_ui.McpServersEditor.attach", return_value=None),
        ):
            assert view.show() == extracted
        assert mcp_client._connections == {}
    finally:
        mcp_client._connections.clear()


def test_setup_module_tabs_wiring_error_propagates():
    dlg = MagicMock()
    with patch(
        "plugin.chatbot.settings_tab_order.iter_settings_tab_modules",
        side_effect=RuntimeError("Tab wiring error"),
    ):
        with pytest.raises(RuntimeError, match="Tab wiring error"):
            setup_module_tabs(dlg)


def test_stt_provider_item_listener_sync_ui(caplog):
    skip_if_release_build("log.debug stripped in release bundle")
    from plugin.chatbot.dialog_views import sync_stt_ui

    # None dialog does nothing
    sync_stt_ui(None)

    # With dialog
    dlg = MagicMock()
    with patch("plugin.chatbot.dialog_views._apply_stt_model_visibility") as mock_apply:
        sync_stt_ui(dlg)
        mock_apply.assert_called_once()

    # Exception in visibility application is swallowed by best_effort and recorded
    caplog.clear()
    with (
        patch("plugin.chatbot.dialog_views._apply_stt_model_visibility", side_effect=RuntimeError("boom")) as mock_apply,
        caplog.at_level("DEBUG", logger="writeragent.errors"),
    ):
        sync_stt_ui(dlg)
    mock_apply.assert_called_once()
    assert any(r.exc_info is not None for r in caplog.records)


def test_tts_test_progress_box_show_or_update(caplog):
    skip_if_release_build("log.debug stripped in release bundle")
    from plugin.chatbot.dialog_views import _TtsTestProgressBox

    ctx = MagicMock()
    box = _TtsTestProgressBox(ctx)
    dlg = MagicMock()
    msg_ctrl = MagicMock()
    dlg.getControl.return_value = msg_ctrl
    box._dlg = dlg

    box.show_or_update("Testing speech...")
    assert msg_ctrl.getModel().Label == "Testing speech..."

    # When closed, show_or_update is a no-op
    box._closed = True
    msg_ctrl.getModel().Label = "Initial"
    box.show_or_update("Should not apply")
    assert msg_ctrl.getModel().Label == "Initial"

    # Exceptions during update are swallowed, UI state is unchanged, and error is recorded
    caplog.clear()
    box._closed = False
    dlg.getControl.reset_mock()
    dlg.getControl.side_effect = RuntimeError("control error")
    with caplog.at_level("DEBUG", logger="writeragent.errors"):
        box.show_or_update("Error message")
    dlg.getControl.assert_called_once_with("Msg")
    assert msg_ctrl.getModel().Label == "Initial"
    assert any(r.exc_info is not None for r in caplog.records)


def test_settings_dialog_retries_on_config_validation_error() -> None:
    from plugin.framework.errors import ConfigValidationError

    dlg = MagicMock()
    dlg.execute.side_effect = [1, 0]

    ctx = MagicMock()
    view = SettingsDialog(ctx)

    with (
        patch.object(view, "_create_dialog"),
        patch.object(view, "_setup_tabs"),
        patch.object(view, "_populate_fields") as mock_populate,
        patch.object(view, "_schedule_initial_models_fetch"),
        patch.object(view, "_apply_sqlite_restrictions"),
        patch.object(view, "_extract_results", return_value={"request_timeout": "-1"}),
        patch("plugin.chatbot.dialog_views.set_active_settings_dialog"),
        patch("plugin.chatbot.dialog_views.clear_active_settings_dialog"),
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=[]),
        patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="https://api.test"),
        patch("plugin.chatbot.dialog_views.msgbox") as mock_msgbox,
        patch(
            "plugin.chatbot.settings_dialog.apply_settings_result",
            side_effect=ConfigValidationError("invalid timeout"),
        ) as mock_apply,
    ):
        view._dlg = dlg
        res = view.show()

    assert res == {}
    assert dlg.execute.call_count == 2
    mock_populate.assert_called_once()
    mock_apply.assert_called_once()
    mock_msgbox.assert_called_once()
    dlg.dispose.assert_called_once()


def test_settings_dialog_reinitializes_logging_after_apply_settings() -> None:
    """SettingsDialog must re-initialize logging after apply_settings_result succeeds."""

    dlg = MagicMock()
    dlg.execute.side_effect = [1, 0]

    ctx = MagicMock()
    view = SettingsDialog(ctx)

    with (
        patch.object(view, "_create_dialog"),
        patch.object(view, "_setup_tabs"),
        patch.object(view, "_populate_fields"),
        patch.object(view, "_schedule_initial_models_fetch"),
        patch.object(view, "_apply_sqlite_restrictions"),
        patch.object(view, "_extract_results", return_value={"core.log_level": "DEBUG"}),
        patch("plugin.chatbot.dialog_views.set_active_settings_dialog"),
        patch("plugin.chatbot.dialog_views.clear_active_settings_dialog"),
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=[]),
        patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="https://api.test"),
        patch("plugin.chatbot.settings_dialog.apply_settings_result") as mock_apply,
        patch("plugin.chatbot.dialog_views.init_logging") as mock_init_logging,
    ):
        view._dlg = dlg
        res = view.show()

    assert res == {"core.log_level": "DEBUG"}
    mock_apply.assert_called_once()
    # init_logging is called once at entry to show() and once after apply_settings_result succeeds
    assert mock_init_logging.call_count == 2
    mock_init_logging.assert_called_with(ctx)


def test_settings_dialog_passes_grammar_painted_endpoint() -> None:
    """SettingsDialog.show forwards the endpoint listener's grammar_painted_endpoint."""
    dlg = MagicMock()
    dlg.execute.side_effect = [1, 0]

    ctx = MagicMock()
    view = SettingsDialog(ctx)
    view._endpoint_listener = MagicMock(grammar_painted_endpoint="https://painted.test")

    with (
        patch.object(view, "_create_dialog"),
        patch.object(view, "_setup_tabs"),
        patch.object(view, "_populate_fields"),
        patch.object(view, "_schedule_initial_models_fetch"),
        patch.object(view, "_apply_sqlite_restrictions"),
        patch.object(view, "_extract_results", return_value={"endpoint": "https://other.test"}),
        patch("plugin.chatbot.dialog_views.set_active_settings_dialog"),
        patch("plugin.chatbot.dialog_views.clear_active_settings_dialog"),
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=[]),
        patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="https://api.test"),
        patch("plugin.chatbot.settings_dialog.apply_settings_result") as mock_apply,
        patch("plugin.chatbot.dialog_views.init_logging"),
    ):
        view._dlg = dlg
        view.show()

    mock_apply.assert_called_once()
    assert mock_apply.call_args.kwargs["grammar_endpoint"] == "https://painted.test"


def test_provider_icon_filename(monkeypatch, tmp_path):
    from plugin.chatbot.dialog_views import provider_icon_filename
    from plugin.framework import menu_icon_dpi as m

    m.reset_menu_icon_dpi_cache()
    # Fallback when none found is _48.png
    monkeypatch.setattr(
        "plugin.framework.menu_icon_dpi.menu_icon_filesystem_paths",
        lambda name: [str(tmp_path / name)],
    )
    assert provider_icon_filename("openrouter", px=16) == "openrouter_48.png"

    # Candidates 16/32/48 and tie-break
    (tmp_path / "openrouter_16.png").write_bytes(b"x")
    (tmp_path / "openrouter_48.png").write_bytes(b"x")
    assert provider_icon_filename("openrouter", px=16) == "openrouter_16.png"
    assert provider_icon_filename("openrouter", px=48) == "openrouter_48.png"
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(m, "probe_vcl_dpi_scale", lambda ctx=None: 2.0)
    assert provider_icon_filename("openrouter") == "openrouter_48.png"


def test_test_connection_uses_endpoint_listener_key():
    """Test Connection sends the key the model fetch would send, not the raw field."""
    from plugin.chatbot.dialog_views import TestConnectionListener

    endpoint_ctrl = MagicMock()
    endpoint_ctrl.getText.return_value = "http://127.0.0.1:8080"
    key_ctrl = MagicMock()
    key_ctrl.getText.return_value = "sk-or-previous-endpoint"
    controls = {"endpoint": endpoint_ctrl, "api_key": key_ctrl}
    sent = []

    ep_listener = MagicMock()
    ep_listener._api_key_override.return_value = ""
    listener = TestConnectionListener(MagicMock(), MagicMock(), ep_listener)
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda dlg, name: controls.get(name)), \
         patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c, *a, **k: c.getText()), \
         patch("plugin.chatbot.quick_setup.check_endpoint_connection", side_effect=lambda ep, key: sent.append((ep, key)) or (True, "ok")), \
         patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, **_kw: fn()), \
         patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn: None):
        listener.on_action_performed(None)
    assert sent and sent[0][1] == ""


def test_key_storage_label_follows_endpoint(fake_keystore):
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework import keystore
    from plugin.framework.config import save
    from plugin.framework.i18n import _

    url = "https://api.test"
    save({"api_keys_by_endpoint": {url: "sk-1"}})

    lbl_ctrl = MagicMock()
    combo_ctrl = MagicMock()
    combo_ctrl.getText.return_value = url
    dlg = MagicMock()
    dlg.getControl.side_effect = lambda name: {"label_api_key": lbl_ctrl}.get(name)

    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, name: {"label_api_key": lbl_ctrl}.get(name)), \
         patch("plugin.chatbot.dialog_views.set_control_text", side_effect=lambda c, t: c.setText(t)):
        EndpointCombinedListener(dlg, MagicMock(), combo_ctrl)
        assert "Fake Store" in lbl_ctrl.setText.call_args.args[0]

        keystore.reset_for_tests(None)
        combo_ctrl.getText.return_value = "https://plain.test"
        EndpointCombinedListener(dlg, MagicMock(), combo_ctrl)
        assert _("plain text") in lbl_ctrl.setText.call_args.args[0]


def test_settings_ok_adopts_connections_the_editor_checked():
    from plugin.mcp_client import client as mcp_client

    entry = {"name": "home", "url": "http://127.0.0.1:8000/mcp"}
    conn = mcp_client.McpServerConnection(entry)
    dlg = MagicMock()
    dlg.execute.return_value = 1

    view = SettingsDialog(MagicMock())
    view._dlg = dlg
    stub_editor = MagicMock()
    stub_editor.save.return_value = [conn]

    with (
        patch.object(view, "_create_dialog"),
        patch.object(view, "_setup_tabs"),
        patch.object(view, "_populate_fields"),
        patch.object(view, "_schedule_initial_models_fetch"),
        patch.object(view, "_apply_sqlite_restrictions"),
        patch.object(view, "_extract_results", return_value={"endpoint": "https://api.test"}),
        patch("plugin.chatbot.dialog_views.get_optional", return_value=None),
        patch("plugin.chatbot.dialog_views.init_logging"),
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=[]),
        patch("plugin.chatbot.settings_dialog.apply_settings_result"),
        patch("plugin.mcp_client.settings_ui.McpServersEditor.attach", return_value=stub_editor),
        patch("plugin.mcp_client.client.configured_servers", return_value=[entry]),
    ):
        view.show()

    assert mcp_client._connections == {"home": conn}
    mcp_client.drop_connections()


def test_ref_in_key_field_is_not_used_as_a_key() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener, SettingsDialog

    combo = MagicMock()
    combo.getText.return_value = "https://api.groq.com/openai/v1"
    api = MagicMock()
    api.getText.return_value = "keystore:deadbeef"
    text_model = MagicMock()
    text_model.getText.return_value = ""

    def get_optional_side_effect(dlg, name):
        if name == "api_key":
            return api
        if name == "text_model":
            return text_model
        return None

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    with (
        patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value="https://api.groq.com/openai/v1"),
        patch("plugin.chatbot.dialog_views.cached_api_key_for_endpoint", return_value=""),
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect),
        patch("plugin.chatbot.dialog_views.get_control_text", return_value="keystore:deadbeef"),
        patch("plugin.chatbot.dialog_views.drop_non_text_models", return_value=[]),
        patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]),
        patch("plugin.chatbot.dialog_views.populate_combobox_with_lru", return_value="") as mock_pop,
    ):
        assert listener._api_key_override() == ""
        listener._apply_dropdowns("https://api.groq.com/openai/v1", models=[])
        assert mock_pop.call_args.kwargs["api_key_override"] == ""

    view = SettingsDialog(MagicMock())
    view._dlg = MagicMock()
    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect),
        patch("plugin.chatbot.dialog_views.populate_combobox_with_lru") as mock_open_pop,
        patch("plugin.chatbot.dialog_views.sync_mcp_config_snippet"),
        patch.object(view, "_setup_audio_listeners"),
    ):
        view._populate_fields(
            [
                {"name": "api_key", "value": "keystore:deadbeef"},
                {"name": "text_model", "value": "llama-3"},
            ],
            "https://api.groq.com/openai/v1",
        )
        assert mock_open_pop.call_args.kwargs["api_key_override"] == ""


def test_endpoint_change_replaces_a_ref_in_the_key_field() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    combo = MagicMock()
    combo.getText.return_value = "https://api.together.xyz/v1"
    api = MagicMock()

    def get_optional_side_effect(dlg, name):
        if name == "api_key":
            return api
        return None

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    listener._synced_endpoint = "https://api.groq.com/openai/v1"

    with (
        patch("plugin.chatbot.dialog_views.api_key_field_text", return_value="sk-together"),
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=get_optional_side_effect),
        patch("plugin.chatbot.dialog_views.set_control_text") as mock_set,
        patch("plugin.chatbot.dialog_views.get_control_text", return_value="keystore:deadbeef"),
    ):
        listener._sync_api_key()
    mock_set.assert_called_once_with(api, "sk-together")


def test_settings_open_with_ref_defers_keystore_read_to_worker(fake_keystore) -> None:
    from plugin.framework import keystore
    from plugin.framework.config import get_config, save

    endpoint = "https://openrouter.ai/api"
    save({"endpoint": endpoint, "api_keys_by_endpoint": {endpoint: "sk-or-secret"}})
    ref = get_config("api_keys_by_endpoint")[endpoint]
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.get_calls = 0

    class _FakeTextCtrl:
        def __init__(self, text: str = "") -> None:
            self._text = text
            self._text_listeners: list[Any] = []
            self._item_listeners: list[Any] = []

        def getText(self) -> str:
            return self._text

        def setText(self, val: str) -> None:
            self._text = val
            for lst in list(self._text_listeners):
                lst.textChanged(MagicMock())

        def addTextListener(self, lst: Any) -> None:
            self._text_listeners.append(lst)

        def removeTextListener(self, lst: Any) -> None:
            self._text_listeners.remove(lst)

        def addItemListener(self, lst: Any) -> None:
            self._item_listeners.append(lst)

        def removeItemListener(self, lst: Any) -> None:
            self._item_listeners.remove(lst)

    ep_ctrl = _FakeTextCtrl(endpoint)
    ak_ctrl = _FakeTextCtrl("")
    ctrls = {"endpoint": ep_ctrl, "api_key": ak_ctrl}

    timers: list[Any] = []

    class _FakeTimer:
        def __init__(self, _delay: float, fn: Any) -> None:
            self.fn = fn
            self.daemon = False
            self.cancelled = False
            timers.append(self)

        def start(self) -> None:
            pass

        def cancel(self) -> None:
            self.cancelled = True

    workers: list[Any] = []
    view = SettingsDialog(MagicMock())
    view._dlg = MagicMock()

    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: ctrls.get(n)),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.set_control_text", side_effect=lambda c, t: c.setText(t)),
        patch("plugin.chatbot.dialog_views.populate_endpoint_selector"),
        patch("plugin.chatbot.dialog_views.populate_settings_control", side_effect=lambda c, f: c.setText(f["value"])),
        patch("plugin.chatbot.dialog_views.sync_mcp_config_snippet"),
        patch.object(view, "_setup_audio_listeners"),
        patch("plugin.chatbot.dialog_views.threading.Timer", _FakeTimer),
        patch("plugin.chatbot.settings_fields.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.settings_fields.run_in_background", side_effect=lambda fn, *_a, **_kw: workers.append(fn)),
        patch("plugin.chatbot.settings_fields.main.post", side_effect=lambda fn: fn()),
    ):
        specs = [
            {"name": "endpoint", "value": endpoint},
            {"name": "api_key", "value": ref},
        ]
        view._populate_fields(specs, endpoint)
        assert view._endpoint_listener is not None
        with patch.object(view._endpoint_listener, "_start_bg_fetch") as mock_bg:
            view._start_secret_reads(specs, endpoint)
            view._schedule_initial_models_fetch(endpoint)
            assert fake_keystore.get_calls == 0
            assert ak_ctrl.getText() == ref
            assert all(t.cancelled for t in timers)
            assert len(workers) == 1
            workers[0]()
            assert ak_ctrl.getText() == "sk-or-secret"
            active_timers = [t for t in timers if not t.cancelled]
            assert len(active_timers) == 1
            with patch("plugin.chatbot.dialog_views.main.post", side_effect=lambda fn: fn()):
                active_timers[0].fn()
            mock_bg.assert_called_once()


def test_provider_starter_different_endpoint_syncs_and_starts_read(fake_keystore) -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener, ProviderStarterListener
    from plugin.framework import keystore
    from plugin.framework.config import get_config, save

    together = "https://api.together.xyz"
    save({"endpoint": "https://openrouter.ai/api", "api_keys_by_endpoint": {together: "sk-tog-secret"}})
    ref = get_config("api_keys_by_endpoint")[together]
    keystore.reset_for_tests(fake_keystore)

    ep_state = {"val": "https://openrouter.ai/api"}
    ak_state = {"val": ""}
    ep_ctrl = MagicMock()
    ak_ctrl = MagicMock()
    ak_ctrl.getText.side_effect = lambda: ak_state["val"]
    ak_ctrl.setText.side_effect = lambda v: ak_state.__setitem__("val", v)
    ctrls = {"endpoint": ep_ctrl, "api_key": ak_ctrl}

    ep_ctrl.getText.side_effect = lambda: ep_state["val"]
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ep_ctrl)

    def _set_ep(v: str) -> None:
        ep_state["val"] = v
        # Real UnoEditControl::setText fires textChanged synchronously.
        listener.textChanged(MagicMock())

    ep_ctrl.setText.side_effect = _set_ep
    # Simulate user typing a new key for endpoint A before clicking Together.
    ak_state["val"] = "sk-typed-for-a"
    listener._user_edited_key = True

    starter = ProviderStarterListener(
        MagicMock(), MagicMock(), together, "https://api.together.ai/settings/api-keys", get_listener=lambda: listener,
    )
    workers: list[Any] = []
    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: ctrls.get(n)),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.set_control_text", side_effect=lambda c, t: c.setText(t)),
        patch("plugin.chatbot.dialog_views.open_url_in_browser"),
        patch("plugin.chatbot.dialog_views.threading.Timer"),
        patch("plugin.chatbot.settings_fields.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.settings_fields.run_in_background", side_effect=lambda fn, *_a, **_kw: workers.append(fn)),
        patch("plugin.chatbot.settings_fields.main.post", side_effect=lambda fn: fn()),
    ):
        starter.on_action_performed(MagicMock())
        assert ak_state["val"] == ref
        assert len(workers) == 1
        workers[0]()

    assert ak_state["val"] == "sk-tog-secret"


def test_provider_starter_same_endpoint_retries_read(fake_keystore) -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener, ProviderStarterListener
    from plugin.framework import keystore
    from plugin.framework.config import get_config, save

    together = "https://api.together.xyz"
    save({"endpoint": together, "api_keys_by_endpoint": {together: "sk-tog-retry"}})
    ref = get_config("api_keys_by_endpoint")[together]
    keystore.reset_for_tests(fake_keystore)

    ep_ctrl = MagicMock()
    ep_ctrl.getText.return_value = together
    ak_state = {"val": ref}
    ak_ctrl = MagicMock()
    ak_ctrl.getText.side_effect = lambda: ak_state["val"]
    ak_ctrl.setText.side_effect = lambda v: ak_state.__setitem__("val", v)
    ctrls = {"endpoint": ep_ctrl, "api_key": ak_ctrl}

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ep_ctrl)
    listener._synced_endpoint = together
    starter = ProviderStarterListener(
        MagicMock(), MagicMock(), together, "https://api.together.ai/settings/api-keys", get_listener=lambda: listener,
    )
    workers: list[Any] = []
    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: ctrls.get(n)),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.set_control_text", side_effect=lambda c, t: c.setText(t)),
        patch("plugin.chatbot.dialog_views.open_url_in_browser"),
        patch("plugin.chatbot.settings_fields.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.settings_fields.run_in_background", side_effect=lambda fn, *_a, **_kw: workers.append(fn)),
        patch("plugin.chatbot.settings_fields.main.post", side_effect=lambda fn: fn()),
    ):
        starter.on_action_performed(MagicMock())
        assert len(workers) == 1
        workers[0]()

    assert ak_state["val"] == "sk-tog-retry"


def test_start_key_read_cancels_pending_debounce_timer() -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    endpoint = "https://openrouter.ai/api"
    combo = MagicMock()
    combo.getText.return_value = endpoint
    api_ctrl = MagicMock()
    api_ctrl.getText.return_value = "keystore:deadbeef"

    timers: list[Any] = []

    class _FakeTimer:
        def __init__(self, _delay: float, fn: Any) -> None:
            self.fn = fn
            self.daemon = False
            self.cancelled = False
            timers.append(self)

        def start(self) -> None:
            pass

        def cancel(self) -> None:
            self.cancelled = True

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: api_ctrl if n == "api_key" else None),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.threading.Timer", _FakeTimer),
        patch("plugin.chatbot.dialog_views.main.post", side_effect=lambda fn: fn()),
        patch("plugin.chatbot.settings_fields.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.settings_fields.run_in_background"),
        patch.object(listener, "_start_bg_fetch") as mock_bg,
    ):
        listener._schedule_debounced_models_fetch()
        assert len(timers) == 1
        listener.start_key_read(endpoint)
        assert timers[0].cancelled is True
        # Even if the timer callback already fired into main.post, stale gen drops it.
        timers[0].fn()
        mock_bg.assert_not_called()


def test_test_connection_with_ref_reads_key_on_worker(fake_keystore) -> None:
    from plugin.chatbot.dialog_views import TestConnectionListener
    from plugin.framework import keystore
    from plugin.framework.config import get_config, save

    endpoint = "https://openrouter.ai/api"
    save({"api_keys_by_endpoint": {endpoint: "sk-conn-secret"}})
    ref = get_config("api_keys_by_endpoint")[endpoint]
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.get_calls = 0

    ep_ctrl = MagicMock()
    ep_ctrl.getText.return_value = endpoint
    ak_ctrl = MagicMock()
    ak_ctrl.getText.return_value = ref
    lbl = MagicMock()
    btn = MagicMock()
    ctrls = {"endpoint": ep_ctrl, "api_key": ak_ctrl, "lbl_test_status": lbl, "btn_test_conn": btn}

    listener = MagicMock()
    workers: list[tuple[Any, dict[str, Any]]] = []
    tc = TestConnectionListener(MagicMock(), MagicMock(), listener)
    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: ctrls.get(n)),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.set_control_text"),
        patch("plugin.chatbot.dialog_views.set_control_enabled"),
        patch("plugin.chatbot.dialog_views.run_in_background", side_effect=lambda fn, **kw: workers.append((fn, kw))),
        patch("plugin.chatbot.dialog_views.main.post", side_effect=lambda fn: fn()),
        patch("plugin.chatbot.quick_setup.check_endpoint_connection", return_value=(True, "OK")) as mock_check,
    ):
        tc.on_action_performed(MagicMock())
        assert fake_keystore.get_calls == 0
        assert len(workers) == 1
        assert workers[0][1].get("dedicated") is True
        workers[0][0]()

    mock_check.assert_called_once_with(endpoint, "sk-conn-secret")


def test_settings_show_starts_config_secret_read(fake_keystore) -> None:
    from plugin.framework import keystore
    from plugin.framework.config import get_config, save

    endpoint = "https://openrouter.ai/api"
    save({
        "endpoint": endpoint,
        "api_keys_by_endpoint": {endpoint: "sk-show-secret"},
        "mcp.tunnel_provider_token": "tok-tunnel-secret",
    })
    api_ref = get_config("api_keys_by_endpoint")[endpoint]
    tok_ref = get_config("mcp.tunnel_provider_token")
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.get_calls = 0

    class _Ctrl:
        def __init__(self, text: str = "") -> None:
            self._text = text

        def getText(self) -> str:
            return self._text

        def setText(self, val: str) -> None:
            self._text = val

        def getModel(self) -> Any:
            return MagicMock()

        def setFocus(self) -> None:
            pass

        def addItemListener(self, _lst: Any) -> None:
            pass

        def removeItemListener(self, _lst: Any) -> None:
            pass

        def addTextListener(self, _lst: Any) -> None:
            pass

        def removeTextListener(self, _lst: Any) -> None:
            pass

    ep_ctrl = _Ctrl(endpoint)
    ak_ctrl = _Ctrl("")
    tok_ctrl = _Ctrl("")
    ctrls = {
        "endpoint": ep_ctrl,
        "api_key": ak_ctrl,
        "mcp__tunnel_provider_token": tok_ctrl,
    }
    specs = [
        {"name": "endpoint", "value": endpoint},
        {"name": "api_key", "value": api_ref},
        {"name": "mcp__tunnel_provider_token", "config_key": "mcp.tunnel_provider_token", "value": tok_ref},
    ]

    workers: list[Any] = []
    view = SettingsDialog(MagicMock())
    fake_dlg = MagicMock()
    fake_dlg.getControl.side_effect = lambda n: ctrls.get(n, _Ctrl())

    def _create_dlg() -> None:
        view._dlg = fake_dlg

    def _exec() -> int:
        assert fake_keystore.get_calls == 0
        assert ak_ctrl.getText() == api_ref
        assert tok_ctrl.getText() == tok_ref
        assert len(workers) == 2
        for w in workers:
            w()
        return 0

    fake_dlg.execute.side_effect = _exec

    with (
        patch.object(view, "_create_dialog", side_effect=_create_dlg),
        patch.object(view, "_setup_tabs"),
        patch.object(view, "_setup_audio_listeners"),
        patch.object(view, "_apply_sqlite_restrictions"),
        patch("plugin.chatbot.dialog_views.set_active_settings_dialog"),
        patch("plugin.chatbot.dialog_views.clear_active_settings_dialog"),
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs),
        patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value=endpoint),
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: ctrls.get(n)),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.set_control_text", side_effect=lambda c, t: c.setText(t)),
        patch("plugin.chatbot.dialog_views.populate_endpoint_selector"),
        patch("plugin.chatbot.dialog_views.populate_settings_control", side_effect=lambda c, f: c.setText(f["value"])),
        patch("plugin.chatbot.dialog_views.sync_mcp_config_snippet"),
        patch("plugin.mcp_client.settings_ui.McpServersEditor.attach", return_value=None),
        patch("plugin.chatbot.dialog_views.threading.Timer"),
        patch("plugin.chatbot.settings_fields.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.settings_fields.run_in_background", side_effect=lambda fn, *_a, **_kw: workers.append(fn)),
        patch("plugin.chatbot.settings_fields.main.post", side_effect=lambda fn: fn()),
    ):
        view.show()

    assert ak_ctrl.getText() == "sk-show-secret"
    assert tok_ctrl.getText() == "tok-tunnel-secret"


def test_selecting_endpoint_while_key_loading_starts_no_keyless_fetch(fake_keystore) -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework import keystore
    from plugin.framework.config import get_config, save

    endpoint = "https://api.together.xyz"
    save({"api_keys_by_endpoint": {endpoint: "sk-tog"}})
    ref = get_config("api_keys_by_endpoint")[endpoint]
    keystore.reset_for_tests(fake_keystore)

    combo = MagicMock()
    combo.getText.return_value = "https://openrouter.ai/api"
    combo.getItem.return_value = endpoint
    api_ctrl = MagicMock()
    text_state = {"val": ""}
    api_ctrl.getText.side_effect = lambda: text_state["val"]
    api_ctrl.setText.side_effect = lambda v: text_state.__setitem__("val", v)

    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    event = MagicMock()
    event.Selected = 0
    combo.getText.side_effect = lambda: endpoint

    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: api_ctrl if n == "api_key" else None),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.set_control_text", side_effect=lambda c, t: c.setText(t)),
        patch("plugin.chatbot.settings_fields.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.settings_fields.run_in_background"),
        patch.object(listener, "_apply_dropdowns") as mock_apply,
        patch.object(listener, "_start_bg_fetch") as mock_bg,
    ):
        listener.itemStateChanged(event)

    assert text_state["val"] == ref
    mock_apply.assert_called_once_with(endpoint, models=None)
    mock_bg.assert_not_called()


def test_key_typed_while_pending_survives(fake_keystore) -> None:
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework import keystore
    from plugin.framework.config import get_config, save

    endpoint = "https://openrouter.ai/api"
    save({"api_keys_by_endpoint": {endpoint: "sk-old"}})
    ref = get_config("api_keys_by_endpoint")[endpoint]
    keystore.reset_for_tests(fake_keystore)

    combo = MagicMock()
    combo.getText.return_value = endpoint
    api_ctrl = MagicMock()
    text_state = {"val": ref}
    api_ctrl.getText.side_effect = lambda: text_state["val"]
    api_ctrl.setText.side_effect = lambda v: text_state.__setitem__("val", v)

    workers: list[Any] = []
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
    with (
        patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: api_ctrl if n == "api_key" else None),
        patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.dialog_views.set_control_text", side_effect=lambda c, t: c.setText(t)),
        patch("plugin.chatbot.settings_fields.get_control_text", side_effect=lambda c: c.getText()),
        patch("plugin.chatbot.settings_fields.run_in_background", side_effect=lambda fn, *_a, **_kw: workers.append(fn)),
        patch("plugin.chatbot.settings_fields.main.post", side_effect=lambda fn: fn()),
    ):
        listener.start_key_read(endpoint)
        text_state["val"] = "sk-user-typed"
        workers[0]()

    assert text_state["val"] == "sk-user-typed"


def test_apply_dropdowns_uses_single_api_key_override() -> None:
    """Cache lookups and combobox population must share one override for missing/pending/ref states."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    endpoint = "https://openrouter.ai/api"
    combo = MagicMock()
    combo.getText.return_value = endpoint
    text_ctrl = MagicMock()
    text_ctrl.getText.return_value = ""
    stt_ctrl = MagicMock()
    stt_ctrl.getText.return_value = ""
    tts_ctrl = MagicMock()
    tts_ctrl.getText.return_value = ""
    image_ctrl = MagicMock()
    image_ctrl.getText.return_value = ""
    api_ctrl = MagicMock()
    api_ctrl.getText.return_value = "keystore:deadbeef"

    def _run(controls: dict[str, Any], *, pending_ref: str | None, models: Any) -> dict[str, list[Any]]:
        seen: dict[str, list[Any]] = {
            "override": [],
            "drop": [],
            "image": [],
            "stt": [],
            "tts": [],
            "pop": [],
        }
        listener = EndpointCombinedListener(MagicMock(), MagicMock(), combo)
        listener._pending_key_ref = pending_ref
        with (
            patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: controls.get(n)),
            patch("plugin.chatbot.dialog_views.get_control_text", side_effect=lambda c: c.getText()),
            patch("plugin.chatbot.dialog_views.get_current_endpoint", return_value=endpoint),
            patch("plugin.chatbot.dialog_views.cached_api_key_for_endpoint", return_value=""),
            patch("plugin.chatbot.dialog_views.drop_non_text_models", side_effect=lambda ep, m, api_key_override=None: seen["drop"].append(api_key_override) or m),
            patch("plugin.chatbot.dialog_views.cached_image_models", side_effect=lambda ep, api_key_override=None: seen["image"].append(api_key_override) or []),
            patch("plugin.chatbot.dialog_views.cached_stt_models", side_effect=lambda ep, api_key_override=None: seen["stt"].append(api_key_override) or []),
            patch("plugin.chatbot.dialog_views.cached_tts_models", side_effect=lambda ep, api_key_override=None: seen["tts"].append(api_key_override) or []),
            patch("plugin.chatbot.dialog_views.populate_combobox_with_lru", side_effect=lambda *a, **kw: seen["pop"].append(kw.get("api_key_override")) or ""),
            patch("plugin.chatbot.dialog_views.sync_tts_ui"),
        ):
            seen["override"].append(listener._api_key_override())
            listener._apply_dropdowns(endpoint, models=models)
        return seen

    base_controls: dict[str, Any] = {
        "text_model": text_ctrl,
        "audio__stt_model": stt_ctrl,
        "audio__tts_model": tts_ctrl,
        "image_model": image_ctrl,
    }
    # Missing api_key control -> None everywhere (use saved key).
    missing = _run(base_controls, pending_ref=None, models=["m1"])
    assert missing["override"] == [None]
    assert missing["drop"] == [None]
    assert missing["image"] == [None]
    assert missing["stt"] == [None]
    assert missing["tts"] == [None]
    assert missing["pop"] == [None, None, None, None]

    # Pending keystore read -> None everywhere (do not flash missing-key placeholder or send ref).
    pending = _run({**base_controls, "api_key": api_ctrl}, pending_ref="keystore:deadbeef", models=None)
    assert pending["override"] == [None]
    assert pending["pop"] == [None, None, None, None]

    # Settled unreadable keystore ref -> "" everywhere (never send the ref token as a key).
    unreadable = _run({**base_controls, "api_key": api_ctrl}, pending_ref=None, models=["m1"])
    assert unreadable["override"] == [""]
    assert unreadable["drop"] == [""]
    assert unreadable["image"] == [""]
    assert unreadable["stt"] == [""]
    assert unreadable["tts"] == [""]
    assert unreadable["pop"] == ["", "", "", ""]


def test_tts_test_progress_box_close_suppresses_disposed_and_handles_window_close() -> None:
    from plugin.chatbot.dialog_views import TtsTestVoiceListener, _TtsTestProgressBox

    class _FakeDisposedError(Exception):
        pass

    # 1. close() suppresses disposed errors on both setVisible and dispose, and stays closed.
    box = _TtsTestProgressBox(MagicMock())
    disposed_dlg = MagicMock()
    disposed_dlg.setVisible.side_effect = _FakeDisposedError("Object already disposed")
    disposed_dlg.dispose.side_effect = _FakeDisposedError("Object already disposed")
    box._dlg = disposed_dlg
    box.close()
    box.close()
    disposed_dlg.setVisible.assert_called_once_with(False)
    disposed_dlg.dispose.assert_called_once()
    with patch("plugin.chatbot.dialog_views.load_writeragent_dialog") as mock_load:
        box.show_or_update("After close")
    mock_load.assert_not_called()

    # 2. Window close button hides the box without disposing it and ignores later updates.
    box2 = _TtsTestProgressBox(MagicMock())
    dlg = MagicMock()
    dlg.getControl.return_value = MagicMock()
    with patch("plugin.chatbot.dialog_views.load_writeragent_dialog", return_value=dlg):
        box2.show_or_update("Downloading...")
    dlg.addTopWindowListener.assert_called_once()
    top_listener = dlg.addTopWindowListener.call_args.args[0]
    dlg.getControl.reset_mock()
    top_listener.windowClosing(MagicMock())
    dlg.setVisible.assert_any_call(False)
    dlg.dispose.assert_not_called()
    with patch("plugin.chatbot.dialog_views.load_writeragent_dialog") as mock_load:
        box2.show_or_update("After window close")
    dlg.getControl.assert_not_called()
    mock_load.assert_not_called()

    # 3. disposing() clears the dialog reference so close() and updates do not touch it.
    box3 = _TtsTestProgressBox(MagicMock())
    dlg3 = MagicMock()
    dlg3.getControl.return_value = MagicMock()
    with patch("plugin.chatbot.dialog_views.load_writeragent_dialog", return_value=dlg3):
        box3.show_or_update("Downloading...")
    top_listener3 = dlg3.addTopWindowListener.call_args.args[0]
    dlg3.getControl.reset_mock()
    dlg3.setVisible.reset_mock()
    top_listener3.disposing(MagicMock())
    box3.close()
    with patch("plugin.chatbot.dialog_views.load_writeragent_dialog") as mock_load:
        box3.show_or_update("After dispose")
    dlg3.setVisible.assert_not_called()
    dlg3.dispose.assert_not_called()
    dlg3.getControl.assert_not_called()
    mock_load.assert_not_called()

    # 4. SettingsDialog._cleanup closes any open progress box via TtsTestVoiceListener.
    settings_dlg = MagicMock()
    test_btn = MagicMock()
    view = SettingsDialog(MagicMock())
    view._dlg = settings_dlg
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda _d, n: test_btn if n == "audio__test_voice" else None):
        view._setup_audio_listeners()
    assert isinstance(view._tts_test_listener, TtsTestVoiceListener)
    progress_dlg = MagicMock()
    progress_dlg.getControl.return_value = MagicMock()
    with patch("plugin.chatbot.dialog_views.load_writeragent_dialog", return_value=progress_dlg):
        view._tts_test_listener._show_progress("Downloading voice...")
    with patch("plugin.chatbot.dialog_views.clear_active_settings_dialog"):
        view._cleanup()
    progress_dlg.setVisible.assert_any_call(False)
    progress_dlg.dispose.assert_called_once()
    # Late progress tick after Settings closed must not open a new box.
    with patch("plugin.chatbot.dialog_views.load_writeragent_dialog") as mock_load:
        view._tts_test_listener._show_progress("Late update")
    mock_load.assert_not_called()
