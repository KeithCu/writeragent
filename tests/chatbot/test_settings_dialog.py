"""Settings dialog field specs (Image tab aspect dropdown)."""

from unittest.mock import MagicMock, patch

from plugin.framework.event_bus import get_event_bus
from plugin.chatbot.settings_dialog import IMAGE_ASPECT_RATIO_LABELS, get_settings_field_specs


def _image_tab_get_config(key: str):
    if key == "image_default_aspect":
        return "Square"
    if key == "image_base_size":
        return 512
    if key == "temperature":
        return 0.7
    if key in ("image_auto_gallery", "image_insert_frame"):
        return True
    return ""


def test_image_default_aspect_has_sidebar_matching_options():
    """Settings Image tab must list the same five aspect labels as the sidebar."""
    with (
        patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api/v1"),
        patch("plugin.chatbot.settings_dialog.get_config", side_effect=_image_tab_get_config),
        patch("plugin.chatbot.settings_dialog.api_key_field_text", return_value=""),
        patch("plugin.chatbot.settings_dialog.get_text_model", return_value="m"),
        patch("plugin.chatbot.settings_dialog.get_image_model", return_value="img"),
        patch("plugin.chatbot.settings_dialog._get_module_field_specs", return_value=[]),
    ):
        specs = get_settings_field_specs(MagicMock())

    aspect = next(s for s in specs if s["name"] == "image_default_aspect")
    labels = tuple(o["label"] for o in aspect["options"])
    values = tuple(o["value"] for o in aspect["options"])
    assert labels == IMAGE_ASPECT_RATIO_LABELS
    assert values == IMAGE_ASPECT_RATIO_LABELS
    assert aspect["value"] == "Square"


def test_image_aspect_ratio_enums_match_labels_and_canonical_ratio():
    from plugin.chatbot.settings_dialog import IMAGE_ASPECT_RATIO_ENUMS, IMAGE_ASPECT_RATIO_LABELS
    from plugin.framework.client.base_provider_shim import canonical_aspect_ratio

    assert tuple(IMAGE_ASPECT_RATIO_ENUMS.keys()) == IMAGE_ASPECT_RATIO_LABELS
    for label, enum in IMAGE_ASPECT_RATIO_ENUMS.items():
        assert canonical_aspect_ratio(named=label) == canonical_aspect_ratio(named=enum)


def test_image_aspect_display_is_translated_value_stays_english():
    """Combo shows gettext labels; Apply stores the English id when it changed.

    Square is the schema default. OK must not write that default just because
    the combo shows the translated caption.
    """
    from plugin.chatbot.settings_dialog import apply_settings_result, get_settings_field_specs

    def fake_gettext(message: str) -> str:
        if message == "Square":
            return "正方形"
        if message == "Landscape (16:9)":
            return "横長"
        return message

    with (
        patch("plugin.chatbot.settings_dialog._", side_effect=fake_gettext),
        patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api/v1"),
        patch("plugin.chatbot.settings_dialog.get_config", side_effect=_image_tab_get_config),
        patch("plugin.chatbot.settings_dialog.api_key_field_text", return_value=""),
        patch("plugin.chatbot.settings_dialog.get_text_model", return_value="m"),
        patch("plugin.chatbot.settings_dialog.get_image_model", return_value="img"),
        patch("plugin.chatbot.settings_dialog._get_module_field_specs", return_value=[]),
        patch("plugin.chatbot.settings_dialog.save") as save,
    ):
        specs = get_settings_field_specs(MagicMock())
        aspect = next(s for s in specs if s["name"] == "image_default_aspect")
        assert aspect["value"] == "正方形"
        assert aspect["options"][0] == {"label": "正方形", "value": "Square"}
        apply_settings_result(MagicMock(), {"image_default_aspect": "横長"})
        save.assert_called_once()
        saved = save.call_args.args[0]
        assert saved["image_default_aspect"] == "Landscape (16:9)"
        save.reset_mock()
        apply_settings_result(MagicMock(), {"image_default_aspect": "正方形"})
        save.assert_not_called()


def test_canonical_aspect_label_maps_translated_and_english():
    from plugin.chatbot.settings_dialog import canonical_aspect_label

    with patch("plugin.chatbot.settings_dialog._", side_effect=lambda message: "正方形" if message == "Square" else message):
        assert canonical_aspect_label("正方形") == "Square"
        assert canonical_aspect_label("Square") == "Square"
        assert canonical_aspect_label("Landscape (16:9)") == "Landscape (16:9)"
        assert canonical_aspect_label("") == "Square"


def test_apply_settings_skips_model_combobox_placeholders():
    """OK must not replace a saved image/STT/TTS model with combo placeholder text."""
    from plugin.chatbot.settings_dialog import apply_settings_result

    stored: dict[str, str] = {}
    specs = [
        {"name": "image_model"},
        {"name": "audio__stt_model"},
        {"name": "audio__tts_model"},
    ]
    saved = {
        "image_model": "flux-saved",
        "audio.stt_model": "whisper-saved",
        "audio.tts_model": "kokoro-saved",
    }

    def _cfg(key: str):
        return saved.get(key, "")

    placeholders = (
        "(Enter API Key to load models)",
        "(Connection failed)",
        "(No image models on this endpoint)",
        "(Default for current endpoint)",
        "",
        "   ",
    )

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=lambda values: stored.update(values)), \
         patch("plugin.chatbot.settings_dialog.get_config", side_effect=_cfg), \
         patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://example.test/v1"), \
         patch("plugin.framework.model_lru.update_lru_history") as mock_lru:
        for placeholder in placeholders:
            stored.clear()
            mock_lru.reset_mock()
            apply_settings_result(MagicMock(), {
                "image_model": placeholder,
                "audio__stt_model": placeholder,
                "audio__tts_model": placeholder,
            })
            assert stored == {}
            mock_lru.assert_not_called()

        apply_settings_result(MagicMock(), {
            "image_model": "  flux-dev  ",
            "audio__stt_model": "whisper-1",
            "audio__tts_model": "hexgrad/Kokoro-82M",
        })

    ep = "https://example.test"
    assert stored.get("image_model") == "flux-dev"
    assert stored.get("audio.stt_model") == "whisper-1"
    assert stored.get("audio.tts_model") == "hexgrad/Kokoro-82M"
    # The three lists ride in the same save dict. No per-key LRU write.
    assert stored.get(f"image_model_lru@{ep}") == ["flux-dev"]
    assert stored.get(f"audio_model_lru@{ep}") == ["whisper-1"]
    assert stored.get(f"tts_model_lru@{ep}") == ["hexgrad/Kokoro-82M"]
    mock_lru.assert_not_called()


def test_apply_settings_writes_audio_stt_model():
    """Speech tab save stores audio.stt_model and does not write legacy stt_model."""
    from plugin.chatbot.settings_dialog import apply_settings_result

    stored = {}
    specs = [{"name": "audio__stt_model", "value": ""}]

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=lambda values: stored.update(values)) as batch, \
         patch("plugin.chatbot.settings_dialog.get_config", return_value=""), \
         patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"), \
         patch("plugin.framework.model_lru.update_lru_history") as mock_lru:
        apply_settings_result(MagicMock(), {"audio__stt_model": "whisper-1"})

    assert stored.get("audio.stt_model") == "whisper-1"
    assert "stt_model" not in stored
    assert stored.get("audio_model_lru@https://openrouter.ai/api") == ["whisper-1"]
    batch.assert_called_once()
    mock_lru.assert_not_called()

def test_apply_settings_result_tts_provider_and_voice():
    from plugin.chatbot.settings_dialog import apply_settings_result

    stored = {}
    specs = [
        {
            "name": "audio__tts_provider",
            "options": [
                {"value": "kokoro", "label": "Kokoro (Local Neural, ONNX CPU)"},
                {"value": "piper", "label": "Piper (Local Fast Neural, CPU)"},
            ],
        },
        {
            "name": "audio__tts_voice",
            "options": [
                {"value": "af_bella", "label": "af_bella (Kokoro US Female - Bella)"},
            ],
        },
    ]

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=lambda values: stored.update(values)), \
         patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"), \
         patch("plugin.framework.config.save") as tts_set:
        apply_settings_result(MagicMock(), {
            "audio__tts_provider": "Kokoro (Local Neural, ONNX CPU)",
            "audio__tts_voice": "af_bella (Kokoro US Female - Bella)",
        })
        tts_set.assert_not_called()
        assert stored.get("audio.tts_provider") == "kokoro"
        assert stored.get("audio.tts_voice_kokoro") == "af_bella"
        assert stored.get("audio.tts_voice") == "af_bella"


def test_apply_settings_voice_display_label_stores_id_for_that_provider():
    """Parenthetical text stores the id for the provider in this result.

    Field specs can still list the other engine's copy of the same words.
    """
    from plugin.chatbot.settings_dialog import apply_settings_result

    stored = {}
    specs = [
        {
            "name": "audio__tts_provider",
            "options": [
                {"value": "kokoro", "label": "Kokoro (Local Neural, ONNX CPU)"},
                {"value": "piper", "label": "Piper (Local Fast Neural, CPU)"},
            ],
        },
        {
            "name": "audio__tts_voice",
            "options": [
                {"value": "ff_siwis", "label": "French Female - Siwis"},
            ],
        },
    ]

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=lambda values: stored.update(values)), \
         patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"), \
         patch("plugin.framework.config.save") as tts_set:
        apply_settings_result(MagicMock(), {
            "audio__tts_provider": "Piper (Local Fast Neural, CPU)",
            "audio__tts_voice": "French Female - Siwis",
        })
        tts_set.assert_not_called()
        assert stored.get("audio.tts_voice_piper") == "fr_FR-siwis-medium"
        assert stored.get("audio.tts_voice") == "fr_FR-siwis-medium"


def test_apply_settings_result_tts_speed():
    from plugin.chatbot.settings_dialog import apply_settings_result

    stored = {}
    disk = {"audio.tts_speed": "1.0x"}
    specs = [
        {
            "name": "audio__tts_speed",
            "options": [
                {"value": "1.0x", "label": "1.0x"},
                {"value": "1.25x", "label": "1.25x"},
                {"value": "2.0x", "label": "2.0x"},
            ],
        },
    ]

    def _save(values):
        stored.clear()
        stored.update(values)
        disk.update(values)

    mock_set = MagicMock(side_effect=_save)

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.get_config", side_effect=lambda k, d=None: disk.get(k, d)), \
         patch("plugin.chatbot.settings_dialog.save", mock_set), \
         patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"):
        # "1.0x" matches disk default -> does not call save
        apply_settings_result(MagicMock(), {"audio__tts_speed": "1.0x"})
        mock_set.assert_not_called()

        # "2.0x" stores "2.0x"
        apply_settings_result(MagicMock(), {"audio__tts_speed": "2.0x"})
        assert stored.get("audio.tts_speed") == "2.0x"

        # "1x" stores "1.0x"
        apply_settings_result(MagicMock(), {"audio__tts_speed": "1x"})
        assert stored.get("audio.tts_speed") == "1.0x"

        # "2x" stores "2.0x"
        apply_settings_result(MagicMock(), {"audio__tts_speed": "2x"})
        assert stored.get("audio.tts_speed") == "2.0x"

        # Select from dropdown: "1.25x"
        apply_settings_result(MagicMock(), {"audio__tts_speed": "1.25x"})
        assert stored.get("audio.tts_speed") == "1.25x"

        # Type custom valid lower number: "0.5"
        apply_settings_result(MagicMock(), {"audio__tts_speed": "0.5"})
        assert stored.get("audio.tts_speed") == "0.5"

        # Type number below 0.25 minimum -> clamped to 0.25
        apply_settings_result(MagicMock(), {"audio__tts_speed": "0.1"})
        assert stored.get("audio.tts_speed") == "0.25"


def test_apply_settings_stt_provider_and_local_model():
    """Speech tab stores canonical provider and Whisper size, including aliases."""
    from plugin.chatbot.settings_dialog import apply_settings_result

    stored = {}
    specs = [
        {
            "name": "audio__stt_provider",
            "options": [
                {"value": "endpoint", "label": "LLM Endpoint"},
                {"value": "local", "label": "Local Whisper (faster-whisper)"},
            ],
        },
        {
            "name": "audio__stt_local_model",
            "options": [
                {"value": "base", "label": "base (~150 MB)"},
                {"value": "small", "label": "small (~500 MB)"},
            ],
        },
    ]

    def _read(key: str) -> str:
        if key in stored:
            return str(stored[key])
        if key == "audio.stt_provider":
            return "endpoint"
        if key == "audio.stt_local_model":
            return "base"
        return ""

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=lambda values: stored.update(values)), \
         patch("plugin.chatbot.settings_dialog.get_config", side_effect=_read), \
         patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"):
        apply_settings_result(MagicMock(), {
            "audio__stt_provider": "Local Whisper (faster-whisper)",
            "audio__stt_local_model": "small (~500 MB)",
        })
        assert stored.get("audio.stt_provider") == "local"
        assert stored.get("audio.stt_local_model") == "small"

        apply_settings_result(MagicMock(), {
            "audio__stt_provider": "faster-whisper",
            "audio__stt_local_model": "BASE",
        })
        assert stored.get("audio.stt_provider") == "local"
        assert stored.get("audio.stt_local_model") == "base"


def test_apply_settings_translated_select_stores_value():
    from plugin.chatbot.settings_dialog import apply_settings_result

    specs = [{
        "name": "doc__grammar_provider",
        "options": [
            {"value": "off", "label": "Off"},
            {"value": "harper", "label": "Harper"},
        ],
    }]

    def _fake_gettext(text: str) -> str:
        return {"Off": "Uit"}.get(text, text)

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.get_config", return_value=""), \
         patch("plugin.chatbot.settings_dialog.save") as batch, \
         patch("plugin.framework.model_lru.update_lru_history"), \
         patch.object(get_event_bus(), "emit"), \
         patch("plugin.chatbot.settings_fields._", side_effect=_fake_gettext):
        apply_settings_result(MagicMock(), {"doc__grammar_provider": "Uit"})
        apply_settings_result(MagicMock(), {"doc__grammar_provider": "Off"})
        apply_settings_result(MagicMock(), {"doc__grammar_provider": "off"})

    assert batch.call_args_list[0].args[0]["doc.grammar_provider"] == "off"
    assert batch.call_args_list[1].args[0]["doc.grammar_provider"] == "off"
    assert batch.call_args_list[2].args[0]["doc.grammar_provider"] == "off"


def test_apply_settings_result_one_batch_no_extra_emit():
    """Endpoint, model, API key, and voice are one save call.

    LRU lists for the keys that changed are in that same dict. This function
    must not emit config:changed itself — that unconditional emit refreshed
    the sidebar mode combo even when the batch wrote nothing.
    """
    from plugin.chatbot.config_ui_helpers import endpoint_from_selector_text
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.url_utils import normalize_endpoint_url

    raw_endpoint = "http://127.0.0.1:9/v1"
    current = endpoint_from_selector_text(raw_endpoint)
    key_slot = normalize_endpoint_url(current)
    specs = [
        {"name": "endpoint"},
        {"name": "text_model"},
        {"name": "api_key"},
        {"name": "temperature"},
        {
            "name": "audio__tts_provider",
            "options": [{"value": "kokoro", "label": "Kokoro (Local Neural, ONNX CPU)"}],
        },
        {"name": "audio__tts_voice"},
    ]
    order: list[str] = []

    def _cfg(key: str):
        if key == "text_model":
            return "old-model"
        if key == "api_keys_by_endpoint":
            return {}
        return ""

    with patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs), \
         patch("plugin.chatbot.settings_dialog.get_config", side_effect=_cfg), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=lambda values, **_kw: order.append(dict(values))) as batch, \
         patch("plugin.chatbot.settings_dialog.migrate_secrets_to_keystore"), \
         patch("plugin.framework.model_lru.update_lru_history", side_effect=lambda *args: order.append({"lru": True})) as lru, \
         patch.object(get_event_bus(), "emit") as emit, \
         patch("plugin.framework.config.save") as single:
        handle = apply_settings_result(MagicMock(), {
            "endpoint": raw_endpoint,
            "text_model": "new-model",
            "api_key": "sk-test",
            "temperature": "0.2",
            "audio__tts_provider": "Kokoro (Local Neural, ONNX CPU)",
            "audio__tts_voice": "af_bella",
        })
        assert handle is not None
        handle.join()

    batch.assert_called_once()
    pending = order[0]
    assert pending["endpoint"] == raw_endpoint
    assert pending["text_model"] == "new-model"
    assert pending["temperature"] == "0.2"
    assert pending["audio.tts_provider"] == "kokoro"
    assert pending["audio.tts_voice"] == "af_bella"
    assert pending["audio.tts_voice_kokoro"] == "af_bella"
    assert pending["api_keys_by_endpoint"][key_slot] == "sk-test"
    assert pending["endpoint_lru"] == [current]
    assert pending[f"model_lru@{current}"] == ["new-model"]
    assert len(order) == 1
    lru.assert_not_called()
    emit.assert_not_called()
    single.assert_not_called()


def test_endpoint_for_api_key_write_keeps_a_stale_secret_on_its_host():
    """A field that still shows the previous host's key is not stored on the new URL.

    A different string was typed for the URL being saved. The same string on
    an unchanged URL is not a write.
    """
    from plugin.chatbot.settings_dialog import endpoint_for_slot_write

    old = "https://openrouter.ai/api/v1"
    new = "http://127.0.0.1:11434/v1"
    assert endpoint_for_slot_write("sk-old", old, new, "sk-old", "") is None
    assert endpoint_for_slot_write("sk-old", old, new, "sk-old", "sk-other") is None
    assert endpoint_for_slot_write("sk-new", old, new, "sk-old", "") == "http://127.0.0.1:11434"
    assert endpoint_for_slot_write("sk-old", old, old, "sk-old", "sk-old") is None
    assert endpoint_for_slot_write("", old, old, "sk-old", "sk-old") == "https://openrouter.ai/api"


def test_ok_does_not_attach_previous_api_key_to_a_new_endpoint():
    """Changing the URL leaves the previous host's key on that host.

    A key typed for the new URL is stored there, and other endpoints' keys
    stay. The batch is still one save.
    """
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.config import get_config, save
    from plugin.framework.url_utils import normalize_endpoint_url

    old = "https://openrouter.ai/api"
    new = "http://127.0.0.1:11434/v1"
    other = "https://api.together.xyz"
    old_norm = normalize_endpoint_url(old)
    new_norm = normalize_endpoint_url(new)
    other_norm = normalize_endpoint_url(other)
    save({"endpoint": old})
    save({"api_keys_by_endpoint": {old: "sk-old"}})
    save({"api_keys_by_endpoint": {other: "sk-keep"}})

    handle = apply_settings_result(MagicMock(), {"endpoint": new, "api_key": "sk-old"})
    if handle is not None:
        handle.join()

    keys = get_config("api_keys_by_endpoint")
    assert normalize_endpoint_url(get_config("endpoint")) == new_norm
    assert keys[old_norm] == "sk-old"
    assert new_norm not in keys
    assert keys[other_norm] == "sk-keep"

    handle = apply_settings_result(MagicMock(), {"endpoint": new, "api_key": "sk-typed"})
    assert handle is not None
    handle.join()

    keys = get_config("api_keys_by_endpoint")
    assert keys[new_norm] == "sk-typed"
    assert keys[old_norm] == "sk-old"
    assert keys[other_norm] == "sk-keep"

    handle = apply_settings_result(MagicMock(), {"endpoint": old, "api_key": "sk-replaced"})
    assert handle is not None
    handle.join()
    keys = get_config("api_keys_by_endpoint")
    assert normalize_endpoint_url(get_config("endpoint")) == old_norm
    assert keys[old_norm] == "sk-replaced"
    assert keys[new_norm] == "sk-typed"
    assert keys[other_norm] == "sk-keep"


def test_ok_does_not_write_unchanged_keys_and_writes_only_real_changes():
    """OK leaves the file alone when every dialog value matches disk.

    A missing key whose schema default is the dialog value is not a change.
    One real edit is the only key passed to save. A translated caption
    that still means the stored id is not a write, and a new choice stores
    the id.
    """
    import json

    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.config import get_config, get_config_file_path, save

    path = get_config_file_path()
    assert path
    save({"text_model": "llama3"})
    before = open(path, encoding="utf-8").read()
    specs = [
        {"name": "text_model"},
        {"name": "temperature", "type": "float"},
        {"name": "request_timeout", "type": "int"},
        {"name": "endpoint"},
        {"name": "api_key"},
        {
            "name": "doc__grammar_proofreader_enabled",
            "config_key": "doc.grammar_proofreader_enabled",
            "options": [
                {"value": "off", "label": "Off"},
                {"value": "harper", "label": "Harper"},
            ],
        },
    ]

    def _fake_gettext(message: str) -> str:
        return "Uit" if message == "Off" else message

    seen: list[set[str]] = []

    def _spy(values: dict) -> None:
        seen.append(set(values))
        save(values)

    with (
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs),
        patch("plugin.chatbot.settings_dialog.save", side_effect=_spy),
        patch("plugin.chatbot.settings_fields._", side_effect=_fake_gettext),
        patch("plugin.framework.model_lru.update_lru_history"),
    ):
        apply_settings_result(MagicMock(), {
            "text_model": "llama3",
            "temperature": get_config("temperature"),
            "request_timeout": get_config("request_timeout"),
            "endpoint": get_config("endpoint"),
            "api_key": "",
            "doc__grammar_proofreader_enabled": "Uit",
        })
        assert seen == []
        assert open(path, encoding="utf-8").read() == before

        apply_settings_result(MagicMock(), {
            "text_model": "llama3",
            "temperature": 0.2,
            "request_timeout": get_config("request_timeout"),
            "endpoint": get_config("endpoint"),
            "api_key": "",
            "doc__grammar_proofreader_enabled": "Uit",
        })

    assert seen == [{"temperature"}]
    body = open(path, encoding="utf-8").read()
    data = json.loads(body[body.index("{"):])
    assert data["text_model"] == "llama3"
    assert data["temperature"] == 0.2
    assert "request_timeout" not in data
    assert "doc.grammar_proofreader_enabled" not in data

    seen.clear()
    with (
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs),
        patch("plugin.chatbot.settings_dialog.save", side_effect=_spy),
        patch("plugin.chatbot.settings_fields._", side_effect=_fake_gettext),
        patch("plugin.framework.model_lru.update_lru_history"),
    ):
        apply_settings_result(MagicMock(), {
            "text_model": "llama3",
            "temperature": 0.2,
            "doc__grammar_proofreader_enabled": "Harper",
        })
    assert seen == [{"doc.grammar_proofreader_enabled"}]
    body = open(path, encoding="utf-8").read()
    data = json.loads(body[body.index("{"):])
    assert data["doc.grammar_proofreader_enabled"] == "harper"
    assert data["temperature"] == 0.2


def test_settings_ok_many_keys_one_write_and_one_emit(tmp_path):
    """Several real edits, including their LRU lists, are one file write and one event.

    An LRU list that already starts with the new value is not a second write.
    """
    import json

    from plugin.chatbot.config_ui_helpers import endpoint_from_selector_text
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.config import _write_config_file, reset_config_for_tests

    path = tmp_path / "writeragent.json"
    old_endpoint = "http://127.0.0.1:11434"
    new_endpoint = "http://127.0.0.1:9/v1"
    normalized = endpoint_from_selector_text(new_endpoint)
    path.write_text(
        json.dumps({
            "endpoint": old_endpoint,
            "text_model": "old-model",
            "image_model": "old-image",
            "additional_instructions": "be brief",
            "temperature": 0.7,
            "scripting.python_venv_path": "/old",
            f"model_lru@{normalized}": ["kept-model"],
        }),
        encoding="utf-8",
    )
    specs = [
        {"name": "endpoint"},
        {"name": "text_model"},
        {"name": "image_model"},
        {"name": "additional_instructions"},
        {"name": "temperature", "type": "float"},
    ]
    reset_config_for_tests()
    real_write = _write_config_file
    try:
        with (
            patch("plugin.framework.config.get_config_file_path", return_value=str(path)),
            patch.object(get_event_bus(), "emit") as emit,
            patch("plugin.framework.config._write_config_file", wraps=real_write) as write,
            patch("plugin.chatbot.settings_dialog.get_settings_field_specs", return_value=specs),
            patch("plugin.framework.model_lru.update_lru_history") as lru,
        ):
            apply_settings_result(MagicMock(), {
                "endpoint": new_endpoint,
                "text_model": "new-model",
                "image_model": "flux-dev",
                "additional_instructions": "be formal",
                "temperature": "0.2",
            })
            assert write.call_count == 1
            assert emit.call_count == 1
            assert emit.call_args.args[0] == "config:changed"
            assert emit.call_args.kwargs["key"] == ""
            assert set(emit.call_args.kwargs["keys"]) == {
                "endpoint",
                "text_model",
                "image_model",
                "additional_instructions",
                "temperature",
                "endpoint_lru",
                f"model_lru@{normalized}",
                f"image_model_lru@{normalized}",
                "prompt_lru",
            }
            lru.assert_not_called()
            body = path.read_text(encoding="utf-8")
            data = json.loads(body[body.index("{"):])
            assert data["endpoint"] == normalized
            assert data["text_model"] == "new-model"
            assert data["image_model"] == "flux-dev"
            assert data["additional_instructions"] == "be formal"
            assert data["temperature"] == 0.2
            assert data["endpoint_lru"] == [normalized]
            assert data[f"model_lru@{normalized}"] == ["new-model", "kept-model"]
            assert data[f"image_model_lru@{normalized}"] == ["flux-dev"]
            assert data["prompt_lru"] == ["be formal"]
            assert data["scripting.python_venv_path"] == "/old"

            # Model id changes, but that id is already the LRU head: still one write, list untouched.
            path.write_text(
                json.dumps({
                    "endpoint": normalized,
                    "text_model": "old-model",
                    "image_model": "flux-dev",
                    "additional_instructions": "be formal",
                    "temperature": 0.2,
                    "scripting.python_venv_path": "/old",
                    f"model_lru@{normalized}": ["target-model", "old-model"],
                }),
                encoding="utf-8",
            )
            reset_config_for_tests()
            write.reset_mock()
            emit.reset_mock()
            apply_settings_result(MagicMock(), {
                "endpoint": new_endpoint,
                "text_model": "target-model",
                "image_model": "flux-dev",
                "additional_instructions": "be formal",
                "temperature": 0.2,
            })
            assert write.call_count == 1
            assert emit.call_count == 1
            assert emit.call_args.kwargs["key"] == "text_model"
            assert emit.call_args.kwargs["keys"] == ("text_model",)
            body = path.read_text(encoding="utf-8")
            data = json.loads(body[body.index("{"):])
            assert data["text_model"] == "target-model"
            assert data[f"model_lru@{normalized}"] == ["target-model", "old-model"]
    finally:
        reset_config_for_tests()


def test_apply_settings_result_uses_passed_field_specs():
    from plugin.chatbot.settings_dialog import apply_settings_result

    specs = [
        {
            "name": "doc__grammar_provider",
            "config_key": "doc.grammar_provider",
            "options": [
                {"value": "off", "label": "Off"},
                {"value": "shared", "label": "Shared kernel"},
            ],
        }
    ]

    def fake_gettext(msg: str) -> str:
        if msg == "Shared kernel":
            return "Gedeelde kernel"
        return msg

    with (
        patch("plugin.chatbot.settings_dialog.get_settings_field_specs", side_effect=AssertionError("rebuilt")),
        patch("plugin.chatbot.settings_dialog.get_config", return_value=""),
        patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://api.test"),
        patch("plugin.chatbot.settings_dialog.save") as mock_save,
        patch("plugin.chatbot.settings_fields._", side_effect=fake_gettext),
    ):
        apply_settings_result(MagicMock(), {"doc__grammar_provider": "Gedeelde kernel"}, specs)
        mock_save.assert_called_once_with({"doc.grammar_provider": "shared"})


def test_ok_migrates_plaintext_keys_and_typed_key_never_hits_disk():
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework import keystore
    from plugin.framework.config import get_api_key_for_endpoint, get_config_file_path, save
    from tests.conftest import FakeKeystoreBackend

    url1 = "https://one.test"
    url2 = "https://two.test"
    save({"endpoint": url1, "api_keys_by_endpoint": {url2: "sk-old-plain"}})

    keystore.reset_for_tests(FakeKeystoreBackend())
    try:
        handle = apply_settings_result(MagicMock(), {"endpoint": url1, "api_key": "sk-new"}, [])
        assert handle is not None
        handle.join()

        raw_bytes = open(get_config_file_path(), "rb").read()
        assert b"sk-new" not in raw_bytes
        assert b"sk-old-plain" not in raw_bytes
        assert get_api_key_for_endpoint(url1) == "sk-new"
        assert get_api_key_for_endpoint(url2) == "sk-old-plain"
    finally:
        keystore.reset_for_tests()


def test_ok_after_unlock_keeps_key_the_locked_field_could_not_show(fake_keystore, monkeypatch):
    from plugin.chatbot.settings_dialog import _get_core_field_specs, apply_settings_result
    from plugin.framework import keystore
    from plugin.framework.config import api_key_slot_value, get_api_key_for_endpoint, save

    url = "https://openrouter.ai/api"
    save({"endpoint": url})
    save({"api_keys_by_endpoint": {url: "sk-1"}})
    ref = api_key_slot_value(url)
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.locked = True

    specs = _get_core_field_specs(url)
    api_spec = next(s for s in specs if s["name"] == "api_key")
    assert api_spec["value"] == ref

    fake_keystore.locked = False
    monkeypatch.setattr(keystore, "LOCKED_RETRY_S", 0.0)
    handle = apply_settings_result(MagicMock(), {"api_key": ref}, specs)
    assert handle is not None
    handle.join()

    keystore.reset_for_tests(fake_keystore)
    assert get_api_key_for_endpoint(url) == "sk-1"


def test_ok_after_endpoint_switch_while_locked_keeps_target_key(fake_keystore, monkeypatch):
    from plugin.chatbot.settings_dialog import _get_core_field_specs, apply_settings_result
    from plugin.framework import keystore
    from plugin.framework.config import api_key_field_text, get_api_key_for_endpoint, save

    url_a = "https://openrouter.ai/api"
    url_b = "https://api.openai.com"
    save({"endpoint": url_a})
    save({"api_keys_by_endpoint": {url_a: "sk-A"}})
    save({"api_keys_by_endpoint": {url_b: "sk-B"}})
    keystore.reset_for_tests(fake_keystore)

    # Open on A while unlocked, then lock before switching to B (as _sync_api_key does).
    specs = _get_core_field_specs(url_a)
    fake_keystore.locked = True
    typed_b = api_key_field_text(url_b)
    assert keystore.is_ref(typed_b)

    fake_keystore.locked = False
    monkeypatch.setattr(keystore, "LOCKED_RETRY_S", 0.0)
    handle = apply_settings_result(MagicMock(), {"api_key": typed_b, "endpoint": url_b}, specs)
    assert handle is not None
    handle.join()

    keystore.reset_for_tests(fake_keystore)
    assert get_api_key_for_endpoint(url_b) == "sk-B"


def test_untouched_locked_password_field_is_not_saved(fake_keystore, monkeypatch):
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.chatbot.settings_fields import build_module_field_specs
    from plugin.framework import keystore
    from plugin.framework.config import get_config, get_secret_config, save

    save({"mcp.tunnel_provider_token": "tok-secret"})
    ref = get_config("mcp.tunnel_provider_token")
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.locked = True

    specs = build_module_field_specs("mcp", control_ids="flat")
    tok_spec = next(s for s in specs if s["config_key"] == "mcp.tunnel_provider_token")
    assert tok_spec["value"] == ref

    fake_keystore.locked = False
    monkeypatch.setattr(keystore, "LOCKED_RETRY_S", 0.0)
    handle = apply_settings_result(MagicMock(), {"tunnel_provider_token": ref}, specs)
    assert handle is not None
    handle.join()

    keystore.reset_for_tests(fake_keystore)
    assert get_secret_config("mcp.tunnel_provider_token") == "tok-secret"


def test_clearing_missing_secret_in_settings_removes_ref(fake_keystore):
    from pathlib import Path

    from plugin.chatbot.settings_dialog import apply_settings_result, get_settings_field_specs
    from plugin.framework import keystore
    from plugin.framework.config import api_key_slot_value, get_config, get_config_file_path, save

    url = "https://openrouter.ai/api"
    save({"endpoint": url, "mcp.tunnel_provider_token": "tok-secret"})
    save({"api_keys_by_endpoint": {url: "sk-1"}})
    api_ref = api_key_slot_value(url)
    tunnel_ref = get_config("mcp.tunnel_provider_token")

    fake_keystore.store.clear()
    keystore.reset_for_tests(fake_keystore)

    specs = get_settings_field_specs(MagicMock())
    handle = apply_settings_result(MagicMock(), {"api_key": "", "mcp__tunnel_provider_token": ""}, specs)
    assert handle is not None
    handle.join()

    assert api_key_slot_value(url) == ""
    assert get_config("mcp.tunnel_provider_token") == ""
    raw_file = Path(get_config_file_path()).read_text(encoding="utf-8")
    assert api_ref not in raw_file
    assert tunnel_ref not in raw_file


def test_ok_with_unrelated_change_keeps_missing_ref(fake_keystore):
    from plugin.chatbot.settings_dialog import apply_settings_result, get_settings_field_specs
    from plugin.framework import keystore
    from plugin.framework.config import api_key_slot_value, get_config, save

    url = "https://openrouter.ai/api"
    save({"endpoint": url, "mcp.tunnel_provider_token": "tok-secret"})
    save({"api_keys_by_endpoint": {url: "sk-1"}})
    api_ref = api_key_slot_value(url)
    tunnel_ref = get_config("mcp.tunnel_provider_token")

    fake_keystore.store.clear()
    keystore.reset_for_tests(fake_keystore)

    specs = get_settings_field_specs(MagicMock())
    handle = apply_settings_result(
        MagicMock(),
        {"api_key": api_ref, "mcp__tunnel_provider_token": tunnel_ref, "temperature": "0.5"},
        specs,
    )
    assert handle is not None
    handle.join()

    assert api_key_slot_value(url) == api_ref
    assert get_config("mcp.tunnel_provider_token") == tunnel_ref


def test_ref_of_previous_endpoint_is_not_saved_under_new_endpoint(fake_keystore):
    from plugin.chatbot.settings_dialog import apply_settings_result, get_settings_field_specs
    from plugin.framework import keystore
    from plugin.framework.config import api_key_slot_value, save

    url_a = "https://openrouter.ai/api"
    url_b = "https://api.openai.com"
    save({"endpoint": url_a})
    save({"api_keys_by_endpoint": {url_a: "sk-A"}})
    ref_a = api_key_slot_value(url_a)
    keystore.reset_for_tests(fake_keystore)
    fake_keystore.locked = True

    specs = get_settings_field_specs(MagicMock())
    handle = apply_settings_result(MagicMock(), {"api_key": ref_a, "endpoint": url_b}, specs)
    assert handle is not None
    handle.join()

    assert api_key_slot_value(url_a) == ref_a
    assert api_key_slot_value(url_b) == ""


def test_ok_migrates_a_server_token(fake_keystore):
    from pathlib import Path

    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework import keystore
    from plugin.framework.config import get_config, get_config_file_path, resolve_entry_secret, save

    keystore.reset_for_tests(None)
    save({"mcp_client.servers": {"home": {"url": "http://localhost:8000/mcp", "token": "tok-plain"}}})
    assert "tok-plain" in Path(get_config_file_path()).read_text(encoding="utf-8")

    keystore.reset_for_tests(fake_keystore)
    handle = apply_settings_result(MagicMock(), {}, [])
    assert handle is not None
    handle.join()

    assert "tok-plain" not in Path(get_config_file_path()).read_text(encoding="utf-8")
    servers = get_config("mcp_client.servers")
    assert resolve_entry_secret("mcp_client.servers", "home", "token", servers["home"]["token"]) == "tok-plain"


def test_apply_settings_result_saves_secrets_and_migrates_off_caller_thread(fake_keystore):
    import threading
    import pytest

    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework import keystore
    from plugin.framework.errors import ConfigValidationError

    caller_tid = threading.get_ident()
    save_calls: list[tuple[int, dict[str, object]]] = []
    migrate_tids: list[int] = []
    entered = threading.Event()
    release = threading.Event()

    def _fake_save(values, **_kw):
        save_calls.append((threading.get_ident(), dict(values)))
        entered.set()
        release.wait(timeout=5)

    def _fake_migrate():
        migrate_tids.append(threading.get_ident())

    keystore.reset_for_tests(fake_keystore)
    with patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=_fake_save), \
         patch("plugin.chatbot.settings_dialog.migrate_secrets_to_keystore", side_effect=_fake_migrate):
        with pytest.raises(ConfigValidationError):
            apply_settings_result(
                MagicMock(),
                {"api_key": "sk-new", "temperature": "not-a-float"},
                [{"name": "temperature", "type": "float"}],
            )
        assert not save_calls

        handle = apply_settings_result(
            MagicMock(),
            {"api_key": "sk-new", "temperature": "0.3"},
            [{"name": "temperature", "type": "float"}],
        )
        assert handle is not None
        assert entered.wait(timeout=5)
        release.set()
        handle.join()

    assert len(save_calls) == 1
    worker_tid, saved_values = save_calls[0]
    assert worker_tid != caller_tid
    assert "api_keys_by_endpoint" in saved_values
    assert saved_values["temperature"] == "0.3"
    assert migrate_tids == [worker_tid]


def test_apply_settings_result_secret_save_error_posts_msgbox(fake_keystore):
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework import keystore

    ctx = MagicMock()
    posted = []
    keystore.reset_for_tests(fake_keystore)
    with patch("plugin.chatbot.settings_dialog.get_current_endpoint", return_value="https://openrouter.ai/api"), \
         patch("plugin.chatbot.settings_dialog.save", side_effect=RuntimeError("disk full")), \
         patch("plugin.chatbot.settings_dialog.main.post", side_effect=posted.append), \
         patch("plugin.chatbot.settings_dialog.msgbox") as mock_msgbox:
        handle = apply_settings_result(ctx, {"api_key": "sk-new"}, [])
        assert handle is not None
        handle.join()

        assert len(posted) == 1
        posted[0]()
        mock_msgbox.assert_called_once()
        assert mock_msgbox.call_args[0][0] is ctx
        assert "disk full" in mock_msgbox.call_args[0][2]


def test_apply_settings_result_grammar_model_per_endpoint(tmp_path):
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.config import get_config, reset_config_for_tests, save
    from plugin.framework.model_lru import MODEL_PLACEHOLDER_ENTER_KEY

    reset_config_for_tests()
    cfg_file = tmp_path / "writeragent.json"
    ep_a = "https://openrouter.ai/api"
    ep_b = "https://api.together.xyz"
    specs = [{"name": "doc__grammar_proofreader_model", "config_key": "doc.grammar_proofreader_model", "value": ""}]

    with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)), \
         patch("plugin.chatbot.settings_dialog.keystore.can_store", return_value=False):
        reset_config_for_tests()
        save({
            "endpoint": ep_b,
            "doc.grammar_proofreader_model": {ep_a: "grammar-a"},
        })

        # 1. Writing B's id keeps A's slot.
        apply_settings_result(MagicMock(), {"endpoint": ep_b, "doc__grammar_proofreader_model": "grammar-b"}, specs)
        assert get_config("doc.grammar_proofreader_model") == {ep_a: "grammar-a", ep_b: "grammar-b"}

        # 2. Unchanged id is not a save key.
        with patch("plugin.chatbot.settings_dialog.save") as mock_save:
            apply_settings_result(MagicMock(), {"endpoint": ep_b, "doc__grammar_proofreader_model": "grammar-b"}, specs)
            mock_save.assert_not_called()

        # 3. Placeholder does not write.
        with patch("plugin.chatbot.settings_dialog.save") as mock_save:
            apply_settings_result(MagicMock(), {"endpoint": ep_b, "doc__grammar_proofreader_model": MODEL_PLACEHOLDER_ENTER_KEY}, specs)
            mock_save.assert_not_called()

        # 4. Empty text pops only the shown endpoint B, keeping A.
        apply_settings_result(MagicMock(), {"endpoint": ep_b, "doc__grammar_proofreader_model": ""}, specs)
        assert get_config("doc.grammar_proofreader_model") == {ep_a: "grammar-a"}

        # 5. Stale box value from saved_endpoint is not copied to a newly pasted endpoint on OK.
        save({"endpoint": ep_a, "doc.grammar_proofreader_model": {ep_a: "grammar-a"}})
        apply_settings_result(MagicMock(), {"endpoint": ep_b, "doc__grammar_proofreader_model": "grammar-a"}, specs)
        assert get_config("doc.grammar_proofreader_model") == {ep_a: "grammar-a"}

        # 6. Clearing a repainted endpoint's box removes its slot even when disk endpoint has none.
        save({"endpoint": ep_a, "doc.grammar_proofreader_model": {ep_a: "", ep_b: "grammar-b"}})
        apply_settings_result(
            MagicMock(),
            {"endpoint": ep_b, "doc__grammar_proofreader_model": ""},
            specs,
            grammar_endpoint=ep_b,
        )
        assert get_config("doc.grammar_proofreader_model") == {}

        # 7. Untouched text painted from B is not written under a newly typed C.
        ep_c = "https://api.openai.com"
        save({"endpoint": ep_a, "doc.grammar_proofreader_model": {ep_a: "grammar-a", ep_b: "grammar-b"}})
        apply_settings_result(
            MagicMock(),
            {"endpoint": ep_c, "doc__grammar_proofreader_model": "grammar-b"},
            specs,
            grammar_endpoint=ep_b,
        )
        assert get_config("doc.grammar_proofreader_model") == {ep_a: "grammar-a", ep_b: "grammar-b"}


def test_apply_settings_trims_api_key_and_treats_whitespace_as_empty():
    """Settings OK trims surrounding whitespace from api_key and treats blank spaces as empty.

    A keystore ref (even with surrounding whitespace) is never written as a key value.
    """
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.config import api_key_slot_value, save

    url = "https://api.example.test"
    save({"endpoint": url})

    with patch("plugin.chatbot.settings_dialog.keystore.can_store", return_value=False):
        with patch("plugin.chatbot.settings_dialog.save") as mock_save:
            handle = apply_settings_result(MagicMock(), {"api_key": "   "}, [])
            assert handle is None
            mock_save.assert_not_called()
        assert api_key_slot_value(url) == ""

        handle = apply_settings_result(MagicMock(), {"api_key": "  sk-new  "}, [])
        assert handle is not None
        handle.join()
        assert api_key_slot_value(url) == "sk-new"

        with patch("plugin.chatbot.settings_dialog.save") as mock_save:
            handle = apply_settings_result(MagicMock(), {"api_key": "  sk-new  "}, [])
            assert handle is None
            mock_save.assert_not_called()

        with patch("plugin.chatbot.settings_dialog.save") as mock_save:
            handle = apply_settings_result(MagicMock(), {"api_key": "  keystore:12345678  "}, [])
            assert handle is None
            mock_save.assert_not_called()
        assert api_key_slot_value(url) == "sk-new"

        handle = apply_settings_result(MagicMock(), {"api_key": "  \t  "}, [])
        assert handle is not None
        handle.join()
        assert api_key_slot_value(url) == ""


def test_endpoint_switch_does_not_copy_or_clear_with_legacy_untrimmed_key():
    """Untrimmed legacy keys are not leaked to or cleared on a newly saved endpoint.

    OK on the same endpoint still rewrites a padded stored key trimmed.
    """
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.config import api_key_slot_value, get_config, save
    from plugin.framework.url_utils import normalize_endpoint_url

    old = "https://openrouter.ai/api"
    new = "http://127.0.0.1:11434/v1"
    old_norm = normalize_endpoint_url(old)
    new_norm = normalize_endpoint_url(new)

    with patch("plugin.chatbot.settings_dialog.keystore.can_store", return_value=False):
        # Legacy padded key on the old host must not be copied to the new host.
        save({"endpoint": old, "api_keys_by_endpoint": {old_norm: "  sk-old  "}})
        handle = apply_settings_result(MagicMock(), {"endpoint": new, "api_key": "  sk-old  "}, [])
        if handle is not None:
            handle.join()
        keys = get_config("api_keys_by_endpoint")
        assert keys[old_norm] == "  sk-old  "
        assert new_norm not in keys

        # Legacy whitespace-only key on the old host must not clear the new host's key.
        save({"endpoint": old, "api_keys_by_endpoint": {old_norm: "   ", new_norm: "sk-B"}})
        handle = apply_settings_result(MagicMock(), {"endpoint": new, "api_key": "   "}, [])
        if handle is not None:
            handle.join()
        keys = get_config("api_keys_by_endpoint")
        assert keys[old_norm] == "   "
        assert keys[new_norm] == "sk-B"

        # Same endpoint OK still rewrites a legacy padded key trimmed.
        save({"endpoint": old, "api_keys_by_endpoint": {old_norm: "  sk-old  "}})
        handle = apply_settings_result(MagicMock(), {"endpoint": old, "api_key": "  sk-old  "}, [])
        if handle is not None:
            handle.join()
        assert api_key_slot_value(old) == "sk-old"
