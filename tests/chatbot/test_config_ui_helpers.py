from unittest.mock import MagicMock, patch
from plugin.framework.event_bus import get_event_bus
from plugin.chatbot.config_ui_helpers import (
    populate_combobox_with_lru,
    sync_sidebar_text_model,
)
import pytest


class TestSyncSidebarTextModel:
    """Sidebar paste must persist combobox text before get_api_config reads text_model."""

    def setup_method(self):
        self.ctx = MagicMock()
        self.config_data = {}
        self.config_writes: list[dict] = []
        self.endpoint = 'https://openrouter.ai/api'

        def mock_get_config(key, default=None):
            if key in self.config_data:
                return self.config_data[key]
            return default if default is not None else ''

        def mock_save(patch, event_key=None):
            self.config_writes.append(dict(patch))
            self.config_data.update(patch)

        self.get_patcher = patch('plugin.chatbot.config_ui_helpers.get_config', side_effect=mock_get_config)
        self.save_patcher = patch('plugin.chatbot.config_ui_helpers.save', side_effect=mock_save)
        self.get_mf_patcher = patch('plugin.framework.client.model_fetcher.get_config', side_effect=mock_get_config)
        self.set_mf_patcher = patch('plugin.framework.client.model_fetcher.save', side_effect=mock_save)
        self.mock_get = self.get_patcher.start()
        self.mock_save = self.save_patcher.start()
        self.get_mf_patcher.start()
        self.mock_mf_save = self.set_mf_patcher.start()
        self.endpoint_patcher = patch('plugin.chatbot.config_ui_helpers.get_current_endpoint', return_value=self.endpoint)
        self.endpoint_patcher.start()

    def teardown_method(self):
        self.get_patcher.stop()
        self.save_patcher.stop()
        self.get_mf_patcher.stop()
        self.set_mf_patcher.stop()
        self.endpoint_patcher.stop()

    def test_pasted_openrouter_model_replaces_stale_text_model(self):
        """Regression: pasted combobox text was LRU-only on Send; API still used old text_model."""
        self.config_data['text_model'] = 'openai/gpt-oss-120b:nitro'
        ctrl = MagicMock()
        ctrl.getText.return_value = 'anthropic/claude-3.7-sonnet'

        with patch('plugin.framework.client.model_fetcher.get_text_model', return_value='openai/gpt-oss-120b:nitro'):
            result = sync_sidebar_text_model(ctrl)

        assert result == 'anthropic/claude-3.7-sonnet'
        assert self.config_data['text_model'] == 'anthropic/claude-3.7-sonnet'
        assert self.config_data[f'model_lru@{self.endpoint}'] == ['anthropic/claude-3.7-sonnet']
        # Model id and LRU list are one save, not set_text_model plus a second write.
        assert len(self.config_writes) == 1
        assert set(self.config_writes[0]) == {'text_model', f'model_lru@{self.endpoint}'}
        self.mock_mf_save.assert_not_called()

    def test_unchanged_model_skips_text_model_write(self):
        self.config_data['text_model'] = 'openai/gpt-oss-120b:nitro'
        ctrl = MagicMock()
        ctrl.getText.return_value = 'openai/gpt-oss-120b:nitro'

        with patch('plugin.framework.client.model_fetcher.get_text_model', return_value='openai/gpt-oss-120b:nitro'):
            sync_sidebar_text_model(ctrl)

        text_model_writes = [
            c for c in self.mock_mf_save.call_args_list if 'text_model' in c.args[0]
        ]
        assert text_model_writes == []
        assert all('text_model' not in write for write in self.config_writes)
        assert len(self.config_writes) <= 1

    def test_placeholder_not_persisted(self):
        self.config_data['text_model'] = 'openai/gpt-oss-120b:nitro'
        ctrl = MagicMock()
        ctrl.getText.return_value = '(Enter API Key to load models)'

        result = sync_sidebar_text_model(ctrl)

        assert result is None
        assert self.config_data['text_model'] == 'openai/gpt-oss-120b:nitro'
        self.mock_mf_save.assert_not_called()

    def test_missing_control_returns_none(self):
        assert sync_sidebar_text_model(None) is None

    def test_sync_then_get_api_config_uses_pasted_model(self):
        """After sync, LlmClient config built via get_api_config must match the combobox."""
        self.config_data.update({
            'text_model': 'openai/gpt-oss-120b:nitro',
            'endpoint': self.endpoint,
            'api_keys_by_endpoint': {},
            'temperature': 0.7,
        })
        ctrl = MagicMock()
        ctrl.getText.return_value = 'anthropic/claude-3.7-sonnet'

        def shared_get_config(key, default=None):
            if key in self.config_data:
                return self.config_data[key]
            return default if default is not None else ''

        def shared_save(patch, event_key=None):
            self.config_data.update(patch)

        with patch('plugin.framework.config.get_config', side_effect=shared_get_config), \
             patch('plugin.framework.config.save', side_effect=shared_save), \
             patch('plugin.framework.client.model_fetcher.get_config', side_effect=shared_get_config), \
             patch('plugin.framework.client.model_fetcher.save', side_effect=shared_save), \
             patch('plugin.framework.client.model_fetcher.get_text_model') as mock_get_text_model:
            mock_get_text_model.side_effect = lambda: str(self.config_data.get('text_model') or '')
            sync_sidebar_text_model(ctrl)

            from plugin.framework.config import get_api_config

            assert get_api_config()['model'] == 'anthropic/claude-3.7-sonnet'


def test_sync_sidebar_text_model_writes_model_and_lru_once(tmp_path):
    """A sidebar model change is one writeragent.json write and one config:changed."""
    import json

    from plugin.framework.config import _write_config_file, reset_config_for_tests

    path = tmp_path / "writeragent.json"
    endpoint = "https://openrouter.ai/api"
    path.write_text(json.dumps({"text_model": "old-model", "scripting.python_venv_path": "/old"}), encoding="utf-8")
    reset_config_for_tests()
    real_write = _write_config_file
    ctrl = MagicMock()
    ctrl.getText.return_value = "new-model"
    try:
        with (
            patch("plugin.framework.config.get_config_file_path", return_value=str(path)),
            patch.object(get_event_bus(), "emit") as emit,
            patch("plugin.framework.config._write_config_file", wraps=real_write) as write,
            patch("plugin.chatbot.config_ui_helpers.get_current_endpoint", return_value=endpoint),
        ):
            assert sync_sidebar_text_model(ctrl) == "new-model"
            assert write.call_count == 1
            assert emit.call_count == 1
            assert emit.call_args.args[0] == "config:changed"
            assert emit.call_args.kwargs["key"] == ""
            assert set(emit.call_args.kwargs["keys"]) == {"text_model", f"model_lru@{endpoint}"}
            body = path.read_text(encoding="utf-8")
            data = json.loads(body[body.index("{"):])
            assert data["text_model"] == "new-model"
            assert data[f"model_lru@{endpoint}"] == ["new-model"]
            assert data["scripting.python_venv_path"] == "/old"

            write.reset_mock()
            emit.reset_mock()
            ctrl.getText.return_value = "newer-model"
            # Head is still new-model, so the id and the list both change, still once.
            sync_sidebar_text_model(ctrl)
            assert write.call_count == 1
            assert emit.call_count == 1
            assert set(emit.call_args.kwargs["keys"]) == {"text_model", f"model_lru@{endpoint}"}

            write.reset_mock()
            emit.reset_mock()
            # Same combobox text: already stored and already the LRU head.
            sync_sidebar_text_model(ctrl)
            assert write.call_count == 0
            emit.assert_not_called()
    finally:
        reset_config_for_tests()


class TestPopulateComboboxWithLruFetchOptions:
    'populate_combobox_with_lru never calls fetch_available_models.'

    def setup_method(self):
        self.ctx = MagicMock()
        self.config_data = {}

        def mock_get_config(key):
            return self.config_data.get(key, '')

        def mock_save(patch, event_key=None):
            self.config_data.update(patch)

        self.get_patcher = patch('plugin.chatbot.config_ui_helpers.get_config', side_effect=mock_get_config)
        self.save_patcher = patch('plugin.chatbot.config_ui_helpers.save', side_effect=mock_save)
        self.get_patcher.start()
        self.save_patcher.start()

    def teardown_method(self):
        self.get_patcher.stop()
        self.save_patcher.stop()

    def test_remote_models_are_listed(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(ctrl, '', 'model_lru', 'http://localhost:8080', remote_models=['m1', 'm2'])
        ctrl.addItems.assert_called()
        items = ctrl.addItems.call_args[0][0]
        assert 'm1' in items
        assert 'm2' in items

    def test_together_empty_lru_merges_default_text_model(self):
        'Defaults still appear when keyed without a remote catalog.'
        self.config_data['model_lru@https://api.together.xyz'] = []
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(
            ctrl, '', 'model_lru', 'https://api.together.xyz',
            api_key_override='test-key',
        )
        ctrl.addItems.assert_called()
        items = ctrl.addItems.call_args[0][0]
        assert 'openai/gpt-oss-120b' in items

    def test_empty_current_val_uses_lru_head_after_sidebar_style_pick(self):
        'Simulates Settings _apply_dropdowns passing "" — active pick must stay LRU head so setText is not a stale model.'
        ep = 'http://localhost:8080'
        self.config_data[f'model_lru@{ep}'] = ['picked-model', 'other-model']
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(ctrl, '', 'model_lru', ep)
        ctrl.setText.assert_called_with('picked-model')

    def test_openrouter_remote_models_merge_nitro_default(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        populate_combobox_with_lru(
            ctrl,
            '',
            'model_lru',
            ep,
            remote_models=['some/other-model', 'openai/gpt-oss-120b'],
        )
        items = ctrl.addItems.call_args[0][0]
        assert items[0] == 'openrouter/free'
        assert 'openai/gpt-oss-120b:nitro' in items
        ctrl.setText.assert_called_with('openai/gpt-oss-120b:nitro')

    def test_openrouter_free_model_prioritized_at_top(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        populate_combobox_with_lru(
            ctrl,
            '',
            'model_lru',
            ep,
            api_key_override='test-key',
        )
        items = ctrl.addItems.call_args[0][0]
        assert items[0] == 'openrouter/free'

    def test_openrouter_nitro_current_val_not_stray(self):
        ctrl = MagicMock()
        endpoint = 'https://openrouter.ai/api'
        current_val = 'openai/gpt-oss-120b:nitro'
        with patch('plugin.chatbot.config_ui_helpers.get_config', return_value=[]):
            populate_combobox_with_lru(
                ctrl, current_val, 'model_lru', endpoint, api_key_override='test-key',
            )
        call_args = ctrl.addItems.call_args[0][0]
        assert current_val in call_args
        ctrl.setText.assert_called_with(current_val)

    def test_openrouter_no_api_key_shows_placeholder_only(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        populate_combobox_with_lru(ctrl, 'llama3.2', 'model_lru', ep, api_key_override='')
        items = list(ctrl.addItems.call_args[0][0])
        assert items == ['(Enter API Key to load models)']
        ctrl.setText.assert_called_with('(Enter API Key to load models)')

    def test_a_model_in_the_endpoints_own_catalog_is_listed_and_kept(self):
        # NVIDIA serves openai/gpt-oss-20b, which the provider table knows only from Groq and Together.
        for keep_blank in (False, True):
            ctrl = MagicMock()
            ctrl.getItemCount.return_value = 0
            shown = populate_combobox_with_lru(
                ctrl, 'openai/gpt-oss-20b', 'model_lru', 'https://integrate.api.nvidia.com',
                remote_models=['z/z', 'openai/gpt-oss-20b'], api_key_override='k', keep_blank=keep_blank,
            )
            assert 'openai/gpt-oss-20b' in list(ctrl.addItems.call_args[0][0])
            assert shown == 'openai/gpt-oss-20b'

        # The catalog's other models are listed too, not only the current one.
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(
            ctrl, 'z/z', 'model_lru', 'https://integrate.api.nvidia.com',
            remote_models=['z/z', 'openai/gpt-oss-20b'], api_key_override='k',
        )
        assert 'openai/gpt-oss-20b' in list(ctrl.addItems.call_args[0][0])

        # With no current model, the endpoint's last-used model is chosen when its catalog has it.
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        with patch('plugin.chatbot.config_ui_helpers.get_config', return_value=['openai/gpt-oss-20b']):
            shown = populate_combobox_with_lru(
                ctrl, '', 'model_lru', 'https://integrate.api.nvidia.com',
                remote_models=['z/z', 'openai/gpt-oss-20b'], api_key_override='k',
            )
        assert shown == 'openai/gpt-oss-20b'

    def test_the_grammar_model_saved_for_this_endpoint_is_kept_before_its_catalog_arrives(self):
        # Settings opens with no catalog yet. The grammar model is saved per endpoint, so it belongs here.
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        shown = populate_combobox_with_lru(
            ctrl, 'openai/gpt-oss-20b', 'model_lru', 'https://integrate.api.nvidia.com',
            api_key_override='k', keep_blank=True,
        )
        assert shown == 'openai/gpt-oss-20b'

    @pytest.mark.parametrize('lru_key, saved', [
        ('model_lru', 'openai/gpt-oss-20b'),
        ('image_model_lru', 'black-forest-labs/FLUX.2-dev'),
        ('audio_model_lru', 'openai/whisper-large-v3'),
        ('tts_model_lru', 'cartesia/sonic-3'),
    ])
    def test_the_saved_model_is_replaced_only_once_the_catalog_lacks_it(self, lru_key, saved):
        # Settings and the sidebar fill the combos before the catalog arrives and save the shown id.
        self.config_data[f'{lru_key}@https://integrate.api.nvidia.com'] = ['z/z']
        for remote_models, expected in ((None, saved), (['z/z'], 'z/z')):
            ctrl = MagicMock()
            ctrl.getItemCount.return_value = 0
            with patch('plugin.chatbot.config_ui_helpers.get_provider_defaults', return_value={}):
                shown = populate_combobox_with_lru(
                    ctrl, saved, lru_key, 'https://integrate.api.nvidia.com',
                    remote_models=remote_models, api_key_override='k',
                )
            assert shown == expected

    def test_the_endpoints_recent_models_are_dropped_only_once_the_catalog_lacks_them(self):
        # Switching Settings back to an endpoint passes no current model, so its recent list decides.
        recent = ['openai/gpt-oss-20b', 'z/z']
        self.config_data['model_lru@https://integrate.api.nvidia.com'] = recent
        for remote_models, expected in ((None, recent), (['z/z'], ['z/z'])):
            ctrl = MagicMock()
            ctrl.getItemCount.return_value = 0
            shown = populate_combobox_with_lru(
                ctrl, '', 'model_lru', 'https://integrate.api.nvidia.com',
                remote_models=remote_models, api_key_override='k',
            )
            assert list(ctrl.addItems.call_args[0][0]) == expected
            assert shown == expected[0]

    def test_ollama_model_filtered_on_openrouter(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(
            ctrl, 'llama3.2', 'model_lru', 'https://openrouter.ai/api', api_key_override='',
        )
        items = ctrl.addItems.call_args[0][0]
        assert 'llama3.2' not in items
        assert '(Enter API Key to load models)' in items

    def test_lmstudio_without_key_is_not_auth_blocked(self):
        # localhost:1234 is LM Studio. An empty key is allowed, same as Ollama.
        self.config_data['model_lru@http://localhost:1234'] = ['local-model']
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(ctrl, '', 'model_lru', 'http://localhost:1234', api_key_override='')
        items = list(ctrl.addItems.call_args[0][0])
        assert 'local-model' in items
        assert '(Enter API Key to load models)' not in items

    def test_placeholder_current_val_ignored_when_models_available(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(
            ctrl,
            '(Enter API Key to load models)',
            'model_lru',
            'http://localhost:11434',
            remote_models=['llama3'],
            api_key_override='',
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert 'llama3' in items
        assert '(Enter API Key to load models)' not in items
        ctrl.setText.assert_called_with('llama3')

    def test_ollama_image_fetch_ok_no_image_models_shows_specific_placeholder(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(
            ctrl, '', 'image_model_lru', 'http://localhost:11434',
            remote_models=[], api_key_override='',
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert '(No image models on this endpoint)' in items
        assert '(Connection failed)' not in items

    def test_connection_failed_only_when_no_catalog(self):
        # Not 11434 or 1234: those are Ollama and LM Studio. An unknown local
        # port stays anonymous, so no catalog is a connection error.
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(ctrl, '', 'model_lru', 'http://127.0.0.1:9', api_key_override='')
        items = list(ctrl.addItems.call_args[0][0])
        assert items == ['(Connection failed)']

    def test_populate_combobox_stray_model_filtering(self):
        ctrl = MagicMock()

        # Scenario: Current val is a Google model, but we just switched to Z.ai (no catalog).
        current_val = "google/gemini-3.1-flash-lite-preview"
        endpoint = "https://api.z.ai/api/paas/v4"

        # Mock get_config to return empty LRU
        with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
            populate_combobox_with_lru(ctrl, current_val, "model_lru", endpoint)

        # Verify that ctrl.addItems was called with the placeholder, NOT the stray Gemini model
        call_args = ctrl.addItems.call_args[0][0]
        assert "(Enter API Key to load models)" in call_args
        assert "google/gemini-3.1-flash-lite-preview" not in call_args

    def test_openrouter_fetch_picks_nitro_not_fusion(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        remote = ['openrouter/fusion', 'some/other-model', 'openai/gpt-oss-120b']
        populate_combobox_with_lru(
            ctrl,
            'llama3.2',
            'model_lru',
            ep,
            remote_models=remote,
            api_key_override='test-key',
        )
        ctrl.setText.assert_called_with('openai/gpt-oss-120b:nitro')

    def test_openrouter_image_remote_models_not_refiltered_by_slug(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        image_ids = ['google/gemini-2.5-flash-image', 'openai/gpt-5-image']
        populate_combobox_with_lru(
            ctrl,
            '',
            'image_model_lru',
            ep,
            remote_models=image_ids,
            api_key_override='test-key',
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert 'google/gemini-2.5-flash-image' in items
        assert 'openai/gpt-5-image' in items

    def test_openrouter_stt_remote_transcription_ids_not_slug_filtered(self):
        """Speech-tab STT remote_models are the transcription list, not slug-filtered chat ids."""
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        remote = ['mistralai/voxtral-mini-transcribe', 'google/gemini-2.5-flash']
        populate_combobox_with_lru(
            ctrl,
            '',
            'audio_model_lru',
            ep,
            remote_models=remote,
            api_key_override='test-key',
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert 'mistralai/voxtral-mini-transcribe' in items
        # No whisper/asr/transcribe substring; keyword filter would have dropped it.
        assert 'google/gemini-2.5-flash' in items
        ctrl.setText.assert_called_with('mistralai/voxtral-mini-transcribe')

    @pytest.mark.parametrize(
        "value, value_2",
        [
            pytest.param('audio_model_lru', 'mistralai/voxtral-mini-transcribe', id="test_openrouter_stt_defaults_voxtral"),
            pytest.param('tts_model_lru', 'hexgrad/Kokoro-82M', id="test_openrouter_tts_defaults_kokoro"),
        ],
    )
    def test_openrouter_stt_defaults_voxtral(self, value, value_2):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        populate_combobox_with_lru(
            ctrl,
            '',
            value,
            ep,
            api_key_override='test-key',
        )
        ctrl.setText.assert_called_with(value_2)


    def test_tts_placeholder_sanitized_and_excluded(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        populate_combobox_with_lru(
            ctrl,
            '(Default for current endpoint)',
            'tts_model_lru',
            ep,
            api_key_override='test-key',
        )
        # Must resolve to real default, not placeholder
        ctrl.setText.assert_called_with('hexgrad/Kokoro-82M')
        items = list(ctrl.addItems.call_args[0][0])
        assert '(Default for current endpoint)' not in items
        assert 'hexgrad/Kokoro-82M' in items

    def test_openrouter_tts_remote_speech_ids_prefer_api_casing(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        self.config_data[f'tts_model_lru@{ep}'] = ['hexgrad/Kokoro-82M']
        remote = ['hexgrad/kokoro-82m', 'x-ai/grok-voice-tts-1.0', 'microsoft/mai-voice-2']
        populate_combobox_with_lru(
            ctrl,
            '',
            'tts_model_lru',
            ep,
            remote_models=remote,
            api_key_override='test-key',
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert 'hexgrad/kokoro-82m' in items
        assert 'x-ai/grok-voice-tts-1.0' in items
        assert 'microsoft/mai-voice-2' in items
        assert 'hexgrad/Kokoro-82M' not in items
        ctrl.setText.assert_called_with('hexgrad/kokoro-82m')

    def test_together_tts_keeps_catalog_and_drops_chat_models(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://api.together.xyz'
        populate_combobox_with_lru(
            ctrl,
            '',
            'tts_model_lru',
            ep,
            remote_models=['openai/gpt-oss-120b', 'cartesia/sonic-4'],
            api_key_override='test-key',
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert 'openai/gpt-oss-120b' not in items
        for mid in (
            'hexgrad/Kokoro-82M',
            'cartesia/sonic',
            'cartesia/sonic-2',
            'cartesia/sonic-3',
            'canopylabs/orpheus-3b-0.1-ft',
            'cartesia/sonic-4',
        ):
            assert mid in items
        ctrl.setText.assert_called_with('hexgrad/Kokoro-82M')

    def test_together_stt_lists_serverless_asr_models(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://api.together.xyz'
        populate_combobox_with_lru(
            ctrl,
            '',
            'audio_model_lru',
            ep,
            api_key_override='test-key',
        )
        items = list(ctrl.addItems.call_args[0][0])
        for mid in (
            'nvidia/parakeet-tdt-0.6b-v3',
            'openai/whisper-large-v3',
            'nvidia/nemotron-3-asr-streaming-0.6b',
            'nvidia/nemotron-3.5-asr-streaming-0.6b',
        ):
            assert mid in items
        assert 'hexgrad/Kokoro-82M' not in items
        assert 'cartesia/sonic' not in items
        ctrl.setText.assert_called_with('nvidia/parakeet-tdt-0.6b-v3')

    def test_together_tts_models_include_sonic(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://api.together.xyz'
        populate_combobox_with_lru(
            ctrl,
            '',
            'tts_model_lru',
            ep,
            api_key_override='test-key',
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert 'hexgrad/Kokoro-82M' in items
        assert 'cartesia/sonic' in items

    def test_tts_model_lru_at_top(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = 'https://openrouter.ai/api'
        with patch('plugin.chatbot.config_ui_helpers.get_config', side_effect=lambda k: ['custom/my-tts'] if k == f'tts_model_lru@{ep}' else None):
            populate_combobox_with_lru(
                ctrl,
                '',
                'tts_model_lru',
                ep,
                api_key_override='test-key',
            )
        items = list(ctrl.addItems.call_args[0][0])
        assert items[0] == 'custom/my-tts'

    def test_populate_combobox_placeholder_no_provider(self):
        ctrl = MagicMock()

        # Scenario: Unknown endpoint, no catalog.
        endpoint = "https://unknown.provider/api"

        with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
            populate_combobox_with_lru(ctrl, "", "model_lru", endpoint)

        call_args = ctrl.addItems.call_args[0][0]
        assert "(Connection failed)" in call_args

    def test_prompt_lru_empty_no_connection_failed(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
            populate_combobox_with_lru(ctrl, "", "prompt_lru", "")
        ctrl.addItems.assert_not_called()
        ctrl.setText.assert_called_with("")

    def test_prompt_lru_empty_ignores_text_model(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
            with patch.dict("plugin.chatbot.config_ui_helpers._REQ_CAP_DEFAULTS", {"text": ("text_model", lambda: "llama3.2")}):
                populate_combobox_with_lru(ctrl, "", "prompt_lru", "")
        ctrl.addItems.assert_not_called()
        ctrl.setText.assert_called_with("")

    def test_prompt_lru_shows_instruction_history_only(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        history = ["Use formal tone", "Be concise"]
        with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=history):
            with patch.dict("plugin.chatbot.config_ui_helpers._REQ_CAP_DEFAULTS", {"text": ("text_model", lambda: "gpt-4o")}):
                populate_combobox_with_lru(ctrl, "Use formal tone", "prompt_lru", "")
        ctrl.addItems.assert_called_once_with(tuple(history), 0)
        ctrl.setText.assert_called_with("Use formal tone")

    def test_image_base_size_lru_empty_no_connection_failed(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
            with patch("plugin.framework.client.model_fetcher.fetch_available_image_models", return_value=["flux-dev"]):
                populate_combobox_with_lru(ctrl, "", "image_base_size_lru", "")
        ctrl.addItems.assert_not_called()
        ctrl.setText.assert_called_with("")

    def test_zai_fetched_bare_models_not_filtered(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = "https://api.z.ai/api/paas"
        populate_combobox_with_lru(
            ctrl, "", "model_lru", ep,
            remote_models=["glm-5.2", "glm-4.7"], api_key_override="zai-key",
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert "glm-5.2" in items
        assert "glm-4.7" in items
        assert "(Connection failed)" not in items

    def test_set_text_model_via_populate_does_not_persist_connection_failed(self):
        from plugin.framework.client.model_fetcher import set_text_model, get_text_model

        self.config_data["text_model"] = "glm-5.2"
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(
            ctrl,
            "glm-5.2",
            "model_lru",
            "https://api.z.ai/api/paas",
            api_key_override="zai-key",
        )
        set_val = ctrl.setText.call_args[0][0]
        set_text_model(set_val, update_lru=False)
        assert self.config_data.get("text_model") == "glm-5.2"
        with patch("plugin.framework.client.model_fetcher.get_config", side_effect=lambda k, d=None: self.config_data.get(k, d)):
            with patch("plugin.framework.client.model_fetcher.get_current_endpoint", return_value="https://api.z.ai/api/paas"):
                assert get_text_model() == "glm-5.2"

    def test_deepseek_bare_model_not_filtered(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = "https://api.deepseek.com"
        populate_combobox_with_lru(
            ctrl, "", "model_lru", ep,
            remote_models=["deepseek-flash", "deepseek-v4-pro"], api_key_override="ds-key",
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert "deepseek-flash" in items
        assert "deepseek-v4-pro" in items

    def test_together_bare_model_filtered(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        ep = "https://api.together.xyz"
        populate_combobox_with_lru(
            ctrl, "", "model_lru", ep,
            remote_models=["llama3.2", "openai/gpt-oss-120b"], api_key_override="tg-key",
        )
        items = list(ctrl.addItems.call_args[0][0])
        assert "llama3.2" not in items
        assert "openai/gpt-oss-120b" in items

    def test_populate_combobox_with_bad_port_does_not_raise(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        result = populate_combobox_with_lru(ctrl, "", "model_lru", "http://localhost:1a")
        assert result == "(Connection failed)"
        ctrl.setText.assert_called_with("(Connection failed)")

    def test_lmstudio_keeps_catalogued_elsewhere_model(self):
        ctrl = MagicMock()
        ctrl.getItemCount.return_value = 0
        populate_combobox_with_lru(
            ctrl,
            "deepseek-flash",
            "model_lru",
            "http://localhost:1234",
        )
        ctrl.setText.assert_called_with("deepseek-flash")


def test_paint_combo_clears_stale_items_on_empty_list():
    from plugin.chatbot.dialogs import set_combo_items

    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 2
    set_combo_items(ctrl, [], "")
    ctrl.removeItems.assert_called_once_with(0, 2)
    ctrl.addItems.assert_not_called()


@pytest.mark.parametrize("effort", ["", "low", "medium", "high", "xhigh", "max"])
def test_reasoning_effort_roundtrip(effort: str) -> None:
    from plugin.chatbot.config_ui_helpers import (
        display_to_reasoning_effort,
        reasoning_effort_to_display,
    )

    assert display_to_reasoning_effort(reasoning_effort_to_display(effort)) == effort


def test_reasoning_effort_edge_cases() -> None:
    from plugin.chatbot.config_ui_helpers import (
        display_to_reasoning_effort,
        reasoning_effort_to_display,
    )

    assert reasoning_effort_to_display(None) == reasoning_effort_to_display("(default)") == "default"
    assert display_to_reasoning_effort("unknown") == ""


def test_populate_reasoning_effort_selector():
    from plugin.chatbot.config_ui_helpers import (
        REASONING_EFFORT_DISPLAY_LABELS,
        populate_reasoning_effort_selector,
    )

    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 0
    model = MagicMock()
    ctrl.getModel.return_value = model

    with patch("plugin.chatbot.config_ui_helpers.get_current_endpoint", return_value="https://api.openai.com/v1"), \
         patch("plugin.chatbot.config_ui_helpers.get_reasoning_effort_for_endpoint", return_value="high"):
        populate_reasoning_effort_selector(ctrl)

    ctrl.addItems.assert_called_with(REASONING_EFFORT_DISPLAY_LABELS, 0)
    ctrl.setText.assert_called_with("hi")
    ctrl.selectItem.assert_called_with("hi", True)


def test_sync_sidebar_reasoning_effort():
    from plugin.chatbot.config_ui_helpers import sync_sidebar_reasoning_effort

    ctrl = MagicMock()
    ctrl.getText.return_value = "med"

    with patch("plugin.chatbot.config_ui_helpers.get_current_endpoint", return_value="https://api.openai.com/v1"), \
         patch("plugin.chatbot.config_ui_helpers.get_reasoning_effort_for_endpoint", return_value=""), \
         patch("plugin.chatbot.config_ui_helpers.set_reasoning_effort_for_endpoint") as mock_set:
        sync_sidebar_reasoning_effort(ctrl)
        mock_set.assert_called_once_with("https://api.openai.com/v1", "medium")

    # Selecting 'default' clears the slot
    ctrl.getText.return_value = "default"
    with patch("plugin.chatbot.config_ui_helpers.get_current_endpoint", return_value="https://api.openai.com/v1"), \
         patch("plugin.chatbot.config_ui_helpers.get_reasoning_effort_for_endpoint", return_value="medium"), \
         patch("plugin.chatbot.config_ui_helpers.set_reasoning_effort_for_endpoint") as mock_set:
        sync_sidebar_reasoning_effort(ctrl)
        mock_set.assert_called_once_with("https://api.openai.com/v1", "")

    # Selecting unchanged does not re-save
    ctrl.getText.return_value = "hi"
    with patch("plugin.chatbot.config_ui_helpers.get_current_endpoint", return_value="https://api.openai.com/v1"), \
         patch("plugin.chatbot.config_ui_helpers.get_reasoning_effort_for_endpoint", return_value="high"), \
         patch("plugin.chatbot.config_ui_helpers.set_reasoning_effort_for_endpoint") as mock_set:
        sync_sidebar_reasoning_effort(ctrl)
        mock_set.assert_not_called()


def test_populate_hides_typed_partials_from_model_lru():
    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 0
    endpoint = "http://localhost:11434"
    lru = ["claude-opus-5-5", "claude-opus-5-", "claude-opus-5", "claude-opus-"]

    with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=lru), \
         patch("plugin.chatbot.config_ui_helpers.get_provider_defaults", return_value={}), \
         patch("plugin.chatbot.config_ui_helpers.merge_provider_default_models"):
        populate_combobox_with_lru(
            ctrl,
            "claude-opus-5-5",
            "model_lru",
            endpoint,
        )

    items = list(ctrl.addItems.call_args.args[0])
    assert "claude-opus-5-5" in items
    assert "claude-opus-5-" not in items
    assert "claude-opus-" not in items


def test_anthropic_image_no_key_shows_enter_api_key_placeholder():
    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 0
    with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
        populate_combobox_with_lru(
            ctrl,
            "",
            "image_model_lru",
            "https://api.anthropic.com",
            api_key_override="",
        )
    items = list(ctrl.addItems.call_args[0][0])
    assert items == ["(Enter API Key to load models)"]
    ctrl.setText.assert_called_with("(Enter API Key to load models)")


def test_anthropic_image_key_present_fetch_ok_no_image_models_shows_no_image_placeholder():
    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 0
    with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
        populate_combobox_with_lru(
            ctrl,
            "",
            "image_model_lru",
            "https://api.anthropic.com",
            remote_models=[],
            api_key_override="sk-ant-test",
        )
    items = list(ctrl.addItems.call_args[0][0])
    assert items == ["(No image models on this endpoint)"]
    ctrl.setText.assert_called_with("(No image models on this endpoint)")


def test_anthropic_image_key_present_no_catalog_never_shows_api_key_placeholder():
    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 0
    with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
        populate_combobox_with_lru(
            ctrl,
            "",
            "image_model_lru",
            "https://api.anthropic.com",
            api_key_override="sk-ant-test",
        )
    items = list(ctrl.addItems.call_args[0][0])
    assert items == ["(Connection failed)"]
    assert "(Enter API Key to load models)" not in items


def test_keep_text_yields_to_missing_key_placeholder():
    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 0
    with patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]):
        populate_combobox_with_lru(
            ctrl,
            "openrouter/free",
            "model_lru",
            "https://openrouter.ai/api",
            api_key_override="",
            keep_text=True,
        )
    ctrl.setText.assert_called_with("(Enter API Key to load models)")


def test_anthropic_switch_without_lru_ignores_other_providers_model():
    from plugin.framework.default_models import get_provider_defaults

    ctrl = MagicMock()
    ctrl.getItemCount.return_value = 0
    with (
        patch("plugin.chatbot.config_ui_helpers.get_config", return_value=[]),
        patch("plugin.chatbot.config_ui_helpers.has_api_key_for_endpoint", return_value=True),
        patch.dict(
            "plugin.chatbot.config_ui_helpers._REQ_CAP_DEFAULTS",
            {"text": ("text_model", lambda: "inception/mercury-2.5")},
        ),
    ):
        selected = populate_combobox_with_lru(
            ctrl,
            "",
            "model_lru",
            "https://api.anthropic.com",
        )
    assert selected == get_provider_defaults("anthropic")["text_model"]
    items = list(ctrl.addItems.call_args[0][0])
    assert "inception/mercury-2.5" not in items


def test_google_combo_lists_each_model_once(tmp_path):
    from plugin.framework.config import reset_config_for_tests, save

    cfg_file = tmp_path / "writeragent.json"
    google_ep = "https://generativelanguage.googleapis.com/v1beta/openai"
    google_norm = "https://generativelanguage.googleapis.com"
    reset_config_for_tests()
    try:
        with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
            reset_config_for_tests()
            save({
                "endpoint": google_ep,
                "text_model": "models/gemini-4-helium",
                f"model_lru@{google_norm}": ["models/gemini-4-helium", "gemini-4-helium"],
            })
            ctrl = MagicMock()
            ctrl.getItemCount.return_value = 0
            shown = populate_combobox_with_lru(
                ctrl,
                "models/gemini-4-helium",
                "model_lru",
                google_ep,
                remote_models=["gemini-4-helium", "gemini-3.1-pro"],
                api_key_override="sk-google",
            )
            items = list(ctrl.addItems.call_args[0][0])
            assert items.count("gemini-4-helium") == 1
            assert "models/gemini-4-helium" not in items
            assert shown == "gemini-4-helium"
            ctrl.setText.assert_called_with("gemini-4-helium")
    finally:
        reset_config_for_tests()


def test_google_image_combo_normalizes_fallback_from_other_saved_endpoint(tmp_path):
    from plugin.framework.config import reset_config_for_tests, save

    cfg_file = tmp_path / "writeragent.json"
    anthropic_ep = "https://api.anthropic.com/v1"
    google_ep = "https://generativelanguage.googleapis.com/v1beta/openai"
    reset_config_for_tests()
    try:
        with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
            reset_config_for_tests()
            save({
                "endpoint": anthropic_ep,
                "image_model": "models/gemini-3.1-flash-image",
            })
            ctrl = MagicMock()
            ctrl.getItemCount.return_value = 0
            shown = populate_combobox_with_lru(
                ctrl,
                "",
                "image_model_lru",
                google_ep,
                remote_models=["gemini-3.1-flash-image"],
                api_key_override="sk-google",
            )
            items = list(ctrl.addItems.call_args[0][0])
            assert items == ["gemini-3.1-flash-image"]
            assert shown == "gemini-3.1-flash-image"
            ctrl.setText.assert_called_with("gemini-3.1-flash-image")
    finally:
        reset_config_for_tests()


def test_saved_gemini_model_not_shown_on_anthropic(tmp_path):
    from plugin.framework.config import reset_config_for_tests, save
    from plugin.framework.default_models import get_provider_defaults
    from plugin.framework.model_lru import MODEL_PLACEHOLDER_CONN_FAILED

    cfg_file = tmp_path / "writeragent.json"
    google_ep = "https://generativelanguage.googleapis.com/v1beta/openai"
    anthropic_ep = "https://api.anthropic.com/v1"
    # xai has no text default in DEFAULT_MODELS, so empty current_val falls through to the saved Google model.
    xai_ep = "https://api.x.ai/v1"
    anthropic_default = get_provider_defaults("anthropic")["text_model"]
    reset_config_for_tests()
    try:
        with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
            reset_config_for_tests()
            save({
                "endpoint": google_ep,
                "text_model": "models/gemini-4-helium",
                "api_keys_by_endpoint": {
                    "https://api.anthropic.com": "sk-ant",
                    "https://api.x.ai": "sk-xai",
                },
            })

            ctrl_ant = MagicMock()
            ctrl_ant.getItemCount.return_value = 0
            shown_ant = populate_combobox_with_lru(
                ctrl_ant,
                "models/gemini-4-helium",
                "model_lru",
                anthropic_ep,
                remote_models=["claude-x"],
            )
            ant_items = list(ctrl_ant.addItems.call_args[0][0])
            assert shown_ant == anthropic_default
            ctrl_ant.setText.assert_called_with(anthropic_default)
            assert all("gemini" not in m and not m.startswith("models/") for m in ant_items)

            ctrl_remote = MagicMock()
            ctrl_remote.getItemCount.return_value = 0
            shown_remote = populate_combobox_with_lru(
                ctrl_remote,
                "",
                "model_lru",
                xai_ep,
                remote_models=["grok-x"],
            )
            remote_items = list(ctrl_remote.addItems.call_args[0][0])
            assert shown_remote == "grok-x"
            ctrl_remote.setText.assert_called_with("grok-x")
            assert all("gemini" not in m and not m.startswith("models/") for m in remote_items)

            ctrl_offline = MagicMock()
            ctrl_offline.getItemCount.return_value = 0
            shown_offline = populate_combobox_with_lru(
                ctrl_offline,
                "",
                "model_lru",
                xai_ep,
                remote_models=None,
            )
            offline_items = list(ctrl_offline.addItems.call_args[0][0])
            assert shown_offline == MODEL_PLACEHOLDER_CONN_FAILED
            ctrl_offline.setText.assert_called_with(MODEL_PLACEHOLDER_CONN_FAILED)
            assert offline_items == [MODEL_PLACEHOLDER_CONN_FAILED]
    finally:
        reset_config_for_tests()
