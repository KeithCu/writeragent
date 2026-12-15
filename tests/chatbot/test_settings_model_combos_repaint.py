# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings > General: a catalog repaint after a provider switch must keep model edits.

Regression: saved endpoint OpenRouter, user switches the endpoint field to
Together and edits Text model. The next fill (catalog landing, API key typing,
Test Connection) compared against the *saved* provider again, reset Text model
to the Together default and moved Image model to the catalog's first id.
"""
from unittest.mock import MagicMock, patch
import pytest

from plugin.framework.url_utils import normalize_endpoint_url

OR = "https://openrouter.ai/api/v1"
TG = "https://api.together.xyz/v1"
TG_TEXT = ["MiniMaxAI/MiniMax-M3", "Qwen/Qwen3-235B-A22B-Instruct-2507-tput"]
TG_IMAGES = ["black-forest-labs/FLUX.1-schnell", "black-forest-labs/FLUX.2-dev"]


@pytest.fixture(autouse=True)
def _cleanup_patches():
    yield
    patch.stopall()


class FakeCombo:
    def __init__(self, text="", items=()):
        self.text = text
        self.items = list(items)

    def getText(self):
        return self.text

    def setText(self, t):
        self.text = t

    def getItemCount(self):
        return len(self.items)

    def getItem(self, i):
        return self.items[i]

    def removeItems(self, pos, count):
        del self.items[pos:pos + count]

    def addItems(self, items, pos):
        self.items[pos:pos] = list(items)


def _setup():
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    save({
        "endpoint": OR,
        "text_model": "openai/gpt-oss-120b:nitro",
        "image_model": "google/gemini-3.1-flash-lite-image",
    })
    save({"api_keys_by_endpoint": {normalize_endpoint_url(TG): "dummy-not-a-key"}})
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo(""),
        "text_model": FakeCombo("openai/gpt-oss-120b:nitro"),
        "image_model": FakeCombo("google/gemini-3.1-flash-lite-image"),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    patch("plugin.chatbot.dialog_views.cached_image_models", side_effect=lambda ep, api_key_override=None: list(TG_IMAGES)).start()
    return listener, ctrls


def test_text_model_edit_survives_catalog_repaint_after_provider_switch():
    listener, ctrls = _setup()
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)):
        ctrls["endpoint"].setText(TG)
        ctrls["api_key"].setText("dummy-not-a-key")
        # First fill after the switch drops the OpenRouter ids (unchanged behavior).
        listener._apply_dropdowns(TG, models=None)
        assert ctrls["text_model"].text == "MiniMaxAI/MiniMax-M3"
        shown_image = ctrls["image_model"].text
        assert shown_image == "black-forest-labs/FLUX.2-dev"

        ctrls["text_model"].setText("Qwen/Qwen3-235B-A22B-Instruct-2507-tput")
        # Catalog lands / key debounce / Test Connection: same provider as last fill.
        listener._apply_dropdowns(TG, models=list(TG_TEXT))

    assert ctrls["text_model"].text == "Qwen/Qwen3-235B-A22B-Instruct-2507-tput"
    assert ctrls["image_model"].text == shown_image
    assert "black-forest-labs/FLUX.1-schnell" in ctrls["image_model"].items


def test_switching_back_to_saved_provider_drops_ids_from_the_one_just_left():
    """Master compared against the saved provider, so OR -> Together -> OR kept the Together slug."""
    listener, ctrls = _setup()
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)):
        ctrls["endpoint"].setText(TG)
        ctrls["api_key"].setText("dummy-not-a-key")
        listener._apply_dropdowns(TG, models=list(TG_TEXT))
        ctrls["text_model"].setText("Qwen/Qwen3-235B-A22B-Instruct-2507-tput")
        # Back to OpenRouter: the Together slug must not be carried over.
        ctrls["endpoint"].setText(OR)
        listener._apply_dropdowns(OR, models=None)

    assert ctrls["text_model"].text != "Qwen/Qwen3-235B-A22B-Instruct-2507-tput"
    assert ctrls["image_model"].text not in TG_IMAGES


def test_together_text_combo_lists_only_text_models():
    from plugin.framework.client.model_fetcher import (
        clear_settings_catalog_cache,
        fetch_available_models,
    )
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from tests.framework.client.test_model_fetcher import TOGETHER_MODELS_BODY

    save({
        "endpoint": OR,
        "text_model": "openai/gpt-oss-120b:nitro",
        "image_model": "google/gemini-3.1-flash-lite-image",
    })
    save({"api_keys_by_endpoint": {normalize_endpoint_url(TG): "dummy-not-a-key"}})
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo(""),
        "text_model": FakeCombo("openai/gpt-oss-120b:nitro"),
        "image_model": FakeCombo("google/gemini-3.1-flash-lite-image"),
        "audio__stt_model": FakeCombo(""),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])

    key = "dummy-not-a-key"
    try:
        with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)):
            ctrls["endpoint"].setText(TG)
            ctrls["api_key"].setText(key)
            key = listener._api_key_override()
            clear_settings_catalog_cache(TG, api_key_override=key)
            with patch("plugin.framework.client.requests.sync_request", return_value=TOGETHER_MODELS_BODY):
                ids = fetch_available_models(TG, api_key_override=key)
            assert ids is not None
            listener._apply_dropdowns(TG, models=ids)

        non_text_ids = {
            row["id"] for row in TOGETHER_MODELS_BODY
            if row["type"] not in ("chat", "language", "code")
        }
        assert not (set(ctrls["text_model"].items) & non_text_ids)
        assert "meta-llama/Llama-3.3-70B-Instruct-Turbo" in ctrls["text_model"].items
        assert "black-forest-labs/FLUX.1-schnell" in ctrls["image_model"].items
        assert "openai/whisper-large-v3" in ctrls["audio__stt_model"].items
    finally:
        clear_settings_catalog_cache(TG, api_key_override=key)


def test_half_typed_model_stays_in_box_and_out_of_list():
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    save({
        "endpoint": OR,
        "text_model": "openrouter/free",
        "image_model": "google/gemini-3.1-flash-lite-image",
    })
    save({"api_keys_by_endpoint": {normalize_endpoint_url(OR): "sk-or-test"}})
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo("sk-or-test"),
        "text_model": FakeCombo("vendor/half-ty"),
        "image_model": FakeCombo("img/half-ty"),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    patch("plugin.chatbot.dialog_views.cached_image_models", return_value=["img/a"]).start()
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)):
        listener._apply_dropdowns(OR, models=["vendor/a"])
        assert ctrls["text_model"].text == "vendor/half-ty"
        assert ctrls["image_model"].text == "img/half-ty"
        assert "vendor/half-ty" not in ctrls["text_model"].items
        assert "img/half-ty" not in ctrls["image_model"].items
        assert "vendor/a" in ctrls["text_model"].items

        listener._apply_dropdowns(OR, models=["vendor/a"])
        assert ctrls["text_model"].text == "vendor/half-ty"
        assert ctrls["image_model"].text == "img/half-ty"
        assert "vendor/half-ty" not in ctrls["text_model"].items
        assert "img/half-ty" not in ctrls["image_model"].items


def test_placeholder_after_switch_does_not_bring_back_saved_provider_model():
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    save({
        "endpoint": OR,
        "text_model": "inception/mercury-2.5",
        "image_model": "google/gemini-3.1-flash-lite-image",
    })
    save({"api_keys_by_endpoint": {normalize_endpoint_url(TG): ""}})
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo(""),
        "text_model": FakeCombo("inception/mercury-2.5"),
        "image_model": FakeCombo("google/gemini-3.1-flash-lite-image"),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    patch("plugin.chatbot.dialog_views.cached_image_models", return_value=list(TG_IMAGES)).start()
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)):
        ctrls["endpoint"].setText(TG)
        listener._apply_dropdowns(TG, models=None)
        assert "Enter API Key" in ctrls["text_model"].text

        ctrls["api_key"].setText("sk-tg-test")
        listener._apply_dropdowns(TG, models=list(TG_TEXT))
        assert ctrls["text_model"].text == "MiniMaxAI/MiniMax-M3"
        assert "inception/mercury-2.5" not in ctrls["text_model"].items


def test_reentering_key_restores_saved_model():
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    save({
        "endpoint": OR,
        "text_model": "openai/gpt-oss-120b:nitro",
        "image_model": "google/gemini-3.1-flash-lite-image",
    })
    save({"api_keys_by_endpoint": {normalize_endpoint_url(OR): "sk-or-test"}})
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo("sk-or-test"),
        "text_model": FakeCombo("openai/gpt-oss-120b:nitro"),
        "image_model": FakeCombo("google/gemini-3.1-flash-lite-image"),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)):
        listener._apply_dropdowns(OR, models=["openai/gpt-oss-120b"])
        assert ctrls["text_model"].text == "openai/gpt-oss-120b:nitro"

        ctrls["api_key"].setText("")
        listener._apply_dropdowns(OR, models=None)
        assert "Enter API Key" in ctrls["text_model"].text

        ctrls["api_key"].setText("sk-or-test")
        listener._apply_dropdowns(OR, models=["openai/gpt-oss-120b"])
        assert ctrls["text_model"].text == "openai/gpt-oss-120b:nitro"


def test_untyped_tts_id_takes_catalog_casing():
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    save({
        "endpoint": OR,
        "audio.tts_model": "hexgrad/Kokoro-82M",
    })
    save({"api_keys_by_endpoint": {normalize_endpoint_url(OR): "sk-or-test"}})
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo("sk-or-test"),
        "text_model": FakeCombo("openrouter/free"),
        "audio__tts_model": FakeCombo("hexgrad/Kokoro-82M"),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)), \
         patch("plugin.chatbot.dialog_views.cached_tts_models", return_value=["hexgrad/kokoro-82m"]), \
         patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]):
        listener._apply_dropdowns(OR, models=["openrouter/free"])
    assert ctrls["audio__tts_model"].text == "hexgrad/kokoro-82m"


def test_custom_url_keeps_edited_text_shows_saved_on_first_fill_and_resets_on_switch():
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    custom_a = "http://gpu.lan:8000/v1"
    custom_b = "http://gpu2.lan:8000/v1"
    save({
        "endpoint": custom_a,
        "text_model": "custom/saved-model",
    })
    ctrls = {
        "endpoint": FakeCombo(custom_a),
        "api_key": FakeCombo(""),
        "text_model": FakeCombo("custom/saved-model"),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)), \
         patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]):
        # First fill shows the saved model, not LRU head.
        listener._apply_dropdowns(custom_a, models=["custom/other", "custom/saved-model"])
        assert ctrls["text_model"].text == "custom/saved-model"

        # Edited text survives a repaint on the same custom URL.
        ctrls["text_model"].setText("custom/half-ty")
        listener._apply_dropdowns(custom_a, models=["custom/other", "custom/saved-model"])
        assert ctrls["text_model"].text == "custom/half-ty"

        # Switching to a different custom URL drops the old text.
        ctrls["endpoint"].setText(custom_b)
        listener._apply_dropdowns(custom_b, models=["custom/b-model"])
        assert ctrls["text_model"].text != "custom/half-ty"
        assert "custom/b-model" in ctrls["text_model"].items


def test_warm_catalog_switch_picks_curated_image_default():
    """Switching to a warm provider picks its default_image instead of the first catalog item."""
    listener, ctrls = _setup()
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)):
        ctrls["endpoint"].setText(TG)
        ctrls["api_key"].setText("dummy-not-a-key")
        # Warm switch: catalog is already populated, and FLUX.1-schnell precedes FLUX.2-dev.
        listener._apply_dropdowns(TG, models=list(TG_TEXT))

    assert ctrls["image_model"].items[0] == "black-forest-labs/FLUX.1-schnell"
    assert ctrls["image_model"].text == "black-forest-labs/FLUX.2-dev"


def test_grammar_model_combo_per_endpoint_repaint_and_blank_handling():
    from plugin.framework.config import save
    from plugin.framework.model_lru import MODEL_PLACEHOLDER_ENTER_KEY
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    or_norm = normalize_endpoint_url(OR)
    tg_norm = normalize_endpoint_url(TG)
    custom_norm = "http://gpu.lan:8000"
    save({
        "endpoint": OR,
        "text_model": "openai/gpt-oss-120b:nitro",
        "doc.grammar_proofreader_model": {or_norm: "or/grammar-model"},
    })
    save({"api_keys_by_endpoint": {tg_norm: "dummy-not-a-key"}})
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo(""),
        "text_model": FakeCombo("openai/gpt-oss-120b:nitro"),
        "image_model": FakeCombo("google/gemini-3.1-flash-lite-image"),
        "doc__grammar_proofreader_model": FakeCombo("or/grammar-model"),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)), \
         patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]):
        # 1. Switch to Together (no grammar slot) -> box becomes "", items are Together text models.
        ctrls["endpoint"].setText(TG)
        ctrls["api_key"].setText("dummy-not-a-key")
        listener._apply_dropdowns(TG, models=list(TG_TEXT))
        assert ctrls["doc__grammar_proofreader_model"].text == ""
        assert ctrls["doc__grammar_proofreader_model"].items == ctrls["text_model"].items

        # 2. Switch back to OpenRouter -> saved slot "or/grammar-model" is restored.
        ctrls["endpoint"].setText(OR)
        listener._apply_dropdowns(OR, models=["or/other", "or/grammar-model"])
        assert ctrls["doc__grammar_proofreader_model"].text == "or/grammar-model"
        assert ctrls["doc__grammar_proofreader_model"].items == ctrls["text_model"].items

        # 3. Half-typed id survives a same-URL repaint.
        ctrls["doc__grammar_proofreader_model"].setText("or/half-ty")
        listener._apply_dropdowns(OR, models=["or/other", "or/grammar-model"])
        assert ctrls["doc__grammar_proofreader_model"].text == "or/half-ty"

        # 4. Clearing the box to "" survives a same-URL repaint.
        ctrls["doc__grammar_proofreader_model"].setText("")
        listener._apply_dropdowns(OR, models=["or/other", "or/grammar-model"])
        assert ctrls["doc__grammar_proofreader_model"].text == ""

        # 5. Placeholder text is not treated as a clear; next same-URL paint keeps saved id.
        ctrls["endpoint"].setText(custom_norm)
        save({"doc.grammar_proofreader_model": {custom_norm: "custom/saved-grammar"}})
        listener._apply_dropdowns(custom_norm, models=["custom/a"])
        assert ctrls["doc__grammar_proofreader_model"].text == "custom/saved-grammar"
        ctrls["doc__grammar_proofreader_model"].setText(MODEL_PLACEHOLDER_ENTER_KEY)
        listener._apply_dropdowns(custom_norm, models=["custom/a"])
        assert ctrls["doc__grammar_proofreader_model"].text == "custom/saved-grammar"


def test_grammar_model_first_paint_keeps_blank_and_preserves_saved_slot():
    from plugin.framework.config import save
    from plugin.chatbot.dialog_views import EndpointCombinedListener

    or_norm = normalize_endpoint_url(OR)
    # 1. No grammar slot on opened endpoint -> first paint keeps box blank.
    save({
        "endpoint": OR,
        "text_model": "openai/gpt-oss-120b:nitro",
        "doc.grammar_proofreader_model": {},
    })
    ctrls = {
        "endpoint": FakeCombo(OR),
        "api_key": FakeCombo(""),
        "text_model": FakeCombo("openai/gpt-oss-120b:nitro"),
        "doc__grammar_proofreader_model": FakeCombo(""),
    }
    listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)), \
         patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]):
        listener._apply_dropdowns(OR, models=["or/a", "or/b"])
    assert ctrls["doc__grammar_proofreader_model"].text == ""
    assert ctrls["doc__grammar_proofreader_model"].items == ctrls["text_model"].items

    # 2. Saved grammar slot on opened endpoint -> first paint shows it.
    save({"doc.grammar_proofreader_model": {or_norm: "or/grammar-saved"}})
    ctrls["doc__grammar_proofreader_model"] = FakeCombo("or/grammar-saved")
    listener2 = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)), \
         patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]):
        listener2._apply_dropdowns(OR, models=["or/a", "or/grammar-saved"])
    assert ctrls["doc__grammar_proofreader_model"].text == "or/grammar-saved"

    # 3. User typed before first catalog paint returns -> typed text is preserved.
    ctrls["doc__grammar_proofreader_model"] = FakeCombo("or/typed-early")
    listener3 = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
    with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)), \
         patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]):
        listener3._apply_dropdowns(OR, models=["or/a", "or/grammar-saved"])
    assert ctrls["doc__grammar_proofreader_model"].text == "or/typed-early"


def test_grammar_model_clear_survives_same_endpoint_repaint_and_removes_slot(tmp_path):
    """Clearing the grammar box, repainting the same endpoint, and saving removes the stored slot."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.chatbot.settings_dialog import apply_settings_result
    from plugin.framework.config import get_config, reset_config_for_tests, save

    anthropic = "https://api.anthropic.com"
    gemini = "https://generativelanguage.googleapis.com"
    cfg_file = tmp_path / "writeragent.json"
    specs = [{"name": "doc__grammar_proofreader_model", "config_key": "doc.grammar_proofreader_model", "value": ""}]

    with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)), \
         patch("plugin.chatbot.settings_dialog.keystore.can_store", return_value=False):
        reset_config_for_tests()
        save({
            "endpoint": anthropic,
            "doc.grammar_proofreader_model": {anthropic: "claude-grammar-a", gemini: "gemini-grammar-b"},
            "api_keys_by_endpoint": {anthropic: "sk-ant"},
        })
        ctrls = {
            "endpoint": FakeCombo(anthropic),
            "api_key": FakeCombo("sk-ant"),
            "text_model": FakeCombo("claude-sonnet"),
            "doc__grammar_proofreader_model": FakeCombo("claude-grammar-a"),
        }
        listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
        with patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)), \
             patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]):
            listener._apply_dropdowns(anthropic, models=["claude-grammar-a", "claude-other"])
            assert ctrls["doc__grammar_proofreader_model"].text == "claude-grammar-a"

            # User clears the box, then a same-endpoint repaint runs (e.g. Test Connection or key edit).
            ctrls["doc__grammar_proofreader_model"].setText("")
            listener._apply_dropdowns(anthropic, models=["claude-grammar-a", "claude-other"])
            assert ctrls["doc__grammar_proofreader_model"].text == ""

            apply_settings_result(
                MagicMock(),
                {"endpoint": anthropic, "doc__grammar_proofreader_model": ctrls["doc__grammar_proofreader_model"].text},
                specs,
                grammar_endpoint=listener.grammar_painted_endpoint,
            )
            assert get_config("doc.grammar_proofreader_model") == {gemini: "gemini-grammar-b"}


def test_endpoint_switch_round_trip_restores_api_key_and_grammar_model(tmp_path):
    """Switching Gemini -> Anthropic restores both the stored API key and grammar model."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework.config import reset_config_for_tests, save

    anthropic = "https://api.anthropic.com"
    gemini = "https://generativelanguage.googleapis.com"
    cfg_file = tmp_path / "writeragent.json"

    with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
        reset_config_for_tests()
        save({
            "endpoint": gemini,
            "doc.grammar_proofreader_model": {
                anthropic: "claude-grammar-a",
                gemini: "gemini-grammar-b",
            },
            "api_keys_by_endpoint": {
                anthropic: "sk-ant-stored",
                gemini: "sk-gem-stored",
            },
        })
        ctrls = {
            "endpoint": FakeCombo(gemini, ["Anthropic", "Gemini (Google AI)"]),
            "api_key": FakeCombo("sk-gem-stored"),
            "text_model": FakeCombo("gemini-2.5-pro"),
            "doc__grammar_proofreader_model": FakeCombo("gemini-grammar-b"),
        }
        listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
        with (
            patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)),
            patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]),
            patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", return_value=True),
            patch("plugin.chatbot.dialog_views.cached_text_models", return_value=["claude-grammar-a"]),
        ):
            listener.itemStateChanged(MagicMock(Selected=0))  # "Anthropic"
            assert ctrls["api_key"].text == "sk-ant-stored"
            assert ctrls["doc__grammar_proofreader_model"].text == "claude-grammar-a"


def test_typed_endpoint_repaints_stored_combos_in_both_directions(tmp_path):
    """Typing a cold endpoint URL repaints stored combos at once in both directions."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework.config import reset_config_for_tests, save
    from plugin.framework.model_lru import lru_config_key

    anthropic = "https://api.anthropic.com"
    gemini = "https://generativelanguage.googleapis.com"
    cfg_file = tmp_path / "writeragent.json"

    with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
        reset_config_for_tests()
        save({
            "endpoint": gemini,
            "doc.grammar_proofreader_model": {
                anthropic: "claude-grammar-a",
                gemini: "gemini-grammar-b",
            },
            "api_keys_by_endpoint": {
                anthropic: "sk-ant-stored",
                gemini: "sk-gem-stored",
            },
            lru_config_key("model_lru", anthropic): ["claude-sonnet-4"],
            lru_config_key("model_lru", gemini): ["gemini-2.5-pro"],
        })
        ctrls = {
            "endpoint": FakeCombo(gemini),
            "api_key": FakeCombo("sk-gem-stored"),
            "text_model": FakeCombo("gemini-2.5-pro"),
            "doc__grammar_proofreader_model": FakeCombo("gemini-grammar-b"),
        }
        listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
        with (
            patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)),
            patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]),
            patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", return_value=False),
            patch("plugin.chatbot.dialog_views.threading.Timer", return_value=MagicMock()),
        ):
            # Gemini -> Anthropic (typed)
            ctrls["endpoint"].setText(anthropic)
            listener.textChanged(MagicMock())
            assert ctrls["api_key"].text == "sk-ant-stored"
            assert ctrls["text_model"].text == "claude-sonnet-4"
            assert ctrls["doc__grammar_proofreader_model"].text == "claude-grammar-a"

            # Anthropic -> Gemini (typed back)
            ctrls["endpoint"].setText(gemini)
            listener.textChanged(MagicMock())
            assert ctrls["api_key"].text == "sk-gem-stored"
            assert ctrls["text_model"].text == "gemini-2.5-pro"
            assert ctrls["doc__grammar_proofreader_model"].text == "gemini-grammar-b"
        listener.close()


def test_typed_endpoint_skips_partial_url_and_same_endpoint(tmp_path):
    """Partial URLs (including partial port edits) and retyping the same URL keep unsaved model edits."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework.config import reset_config_for_tests, save

    ollama = "http://localhost:11434/v1"
    cfg_file = tmp_path / "writeragent.json"

    with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
        reset_config_for_tests()
        save({
            "endpoint": ollama,
            "doc.grammar_proofreader_model": {ollama: "llama-grammar"},
        })
        ctrls = {
            "endpoint": FakeCombo(ollama),
            "api_key": FakeCombo(""),
            "text_model": FakeCombo("llama3.2"),
            "doc__grammar_proofreader_model": FakeCombo("llama-grammar"),
        }
        listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
        with (
            patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)),
            patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]),
            patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", return_value=False),
            patch("plugin.chatbot.dialog_views.threading.Timer", return_value=MagicMock()),
        ):
            # Same endpoint retyped preserves user's in-progress edits.
            ctrls["text_model"].setText("edited-chat-model")
            ctrls["doc__grammar_proofreader_model"].setText("edited-grammar-model")
            ctrls["endpoint"].setText(ollama)
            listener.textChanged(MagicMock())
            assert ctrls["text_model"].text == "edited-chat-model"
            assert ctrls["doc__grammar_proofreader_model"].text == "edited-grammar-model"

            # Deleting one digit of the port ("11434" -> "1143") and typing it back
            # must not repaint or overwrite unsaved chat/grammar edits.
            ctrls["endpoint"].setText("http://localhost:1143/v1")
            listener.textChanged(MagicMock())
            assert ctrls["text_model"].text == "edited-chat-model"
            assert ctrls["doc__grammar_proofreader_model"].text == "edited-grammar-model"

            ctrls["endpoint"].setText(ollama)
            listener.textChanged(MagicMock())
            assert ctrls["text_model"].text == "edited-chat-model"
            assert ctrls["doc__grammar_proofreader_model"].text == "edited-grammar-model"
        listener.close()


def test_typed_endpoint_paints_while_keystore_read_is_pending(tmp_path):
    """Typing an endpoint whose key is an uncached keystore ref paints stored combos at once."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework.config import reset_config_for_tests, save
    from plugin.framework.model_lru import lru_config_key

    anthropic = "https://api.anthropic.com"
    gemini = "https://generativelanguage.googleapis.com"
    cfg_file = tmp_path / "writeragent.json"

    with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
        reset_config_for_tests()
        save({
            "endpoint": gemini,
            "doc.grammar_proofreader_model": {
                anthropic: "claude-grammar-a",
                gemini: "gemini-grammar-b",
            },
            "api_keys_by_endpoint": {
                anthropic: "keystore:12345678",
                gemini: "sk-gem-stored",
            },
            lru_config_key("model_lru", anthropic): ["claude-sonnet-4"],
        })
        ctrls = {
            "endpoint": FakeCombo(gemini),
            "api_key": FakeCombo("sk-gem-stored"),
            "text_model": FakeCombo("gemini-2.5-pro"),
            "doc__grammar_proofreader_model": FakeCombo("gemini-grammar-b"),
        }
        listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])
        with (
            patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)),
            patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]),
            patch("plugin.framework.keystore.get_secret", side_effect=AssertionError("keystore read on the UI thread")),
            patch("plugin.chatbot.dialog_views.read_secret_in_background") as mock_read,
            patch("plugin.chatbot.dialog_views.threading.Timer", return_value=MagicMock()),
        ):
            ctrls["endpoint"].setText(anthropic)
            listener.textChanged(MagicMock())
            assert mock_read.called
            assert ctrls["api_key"].text == "keystore:12345678"
            assert ctrls["text_model"].text == "claude-sonnet-4"
            assert ctrls["doc__grammar_proofreader_model"].text == "claude-grammar-a"
        listener.close()


def test_typed_cold_endpoint_then_back_to_warm_endpoint_repaints_warm_catalog(tmp_path):
    """Typing cold B after warm A, then typing back to warm A must repaint A's warm catalog."""
    from plugin.chatbot.dialog_views import EndpointCombinedListener
    from plugin.framework.config import reset_config_for_tests, save
    from plugin.framework.model_lru import lru_config_key

    anthropic = "https://api.anthropic.com"
    gemini = "https://generativelanguage.googleapis.com"
    cfg_file = tmp_path / "writeragent.json"

    with patch("plugin.framework.config.get_config_file_path", return_value=str(cfg_file)):
        reset_config_for_tests()
        save({
            "endpoint": gemini,
            "doc.grammar_proofreader_model": {
                anthropic: "claude-grammar-a",
                gemini: "gemini-grammar-b",
            },
            "api_keys_by_endpoint": {
                anthropic: "sk-ant-stored",
                gemini: "sk-gem-stored",
            },
            lru_config_key("model_lru", anthropic): ["claude-sonnet-4"],
            lru_config_key("model_lru", gemini): ["gemini-2.5-pro"],
        })
        ctrls = {
            "endpoint": FakeCombo(gemini),
            "api_key": FakeCombo("sk-gem-stored"),
            "text_model": FakeCombo("gemini-2.5-pro"),
            "doc__grammar_proofreader_model": FakeCombo("gemini-grammar-b"),
        }
        listener = EndpointCombinedListener(MagicMock(), MagicMock(), ctrls["endpoint"])

        def _is_warm(ep, api_key_override=None):
            return normalize_endpoint_url(ep) == normalize_endpoint_url(gemini)

        with (
            patch("plugin.chatbot.dialog_views.get_optional", side_effect=lambda d, n: ctrls.get(n)),
            patch("plugin.chatbot.dialog_views.cached_image_models", return_value=[]),
            patch("plugin.chatbot.dialog_views.settings_catalog_is_warm", side_effect=_is_warm),
            patch("plugin.chatbot.dialog_views.cached_text_models", return_value=["gemini-2.5-pro", "gemini-2.5-flash"]),
            patch("plugin.chatbot.dialog_views.threading.Timer", return_value=MagicMock()),
        ):
            # 1. Warm Gemini is applied.
            listener._apply_warm_catalog(gemini, "sk-gem-stored")
            assert "gemini-2.5-flash" in ctrls["text_model"].items

            # 2. User types cold Anthropic -> stored Anthropic values appear at once.
            ctrls["endpoint"].setText(anthropic)
            listener.textChanged(MagicMock())
            assert ctrls["doc__grammar_proofreader_model"].text == "claude-grammar-a"

            # 3. Before Anthropic's fetch lands, user types back to warm Gemini -> warm catalog repaints.
            ctrls["endpoint"].setText(gemini)
            listener.textChanged(MagicMock())
            assert ctrls["doc__grammar_proofreader_model"].text == "gemini-grammar-b"
            assert "gemini-2.5-flash" in ctrls["text_model"].items
        listener.close()
