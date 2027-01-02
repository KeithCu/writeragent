# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for TTS voice catalog, scoped voice resolution, and settings."""

from unittest.mock import patch

from plugin.audio.tts_voices import (
    VoiceContext,
    _preferred_harvested_voice,
    canonical_voice_id,
    catalog_voice_display_label,
    clean_provider_name,
    clean_voice_name,
    get_default_voice_for_locale,
    get_scoped_tts_voice,
    get_voice_catalog,
    get_voice_family,
    match_voice_id,
    parse_tts_speed,
    pick_voice_id,
    resolve_voice_context,
    settings_voice_options,
    split_display_label,
    voice_choice_to_id,
    voice_options_for_provider,
)
from plugin.audio.voice_catalog import (
    KOKORO_CATALOG_ITEMS as _KOKORO_CATALOG_ITEMS,
    LOCALE_TO_PIPER_DEFAULT,
    PIPER_VOICE_MODELS as _PIPER_VOICE_MODELS,
)
from plugin.framework.client import model_fetcher as cfg


def test_clean_provider_and_voice_names():
    assert clean_provider_name("Kokoro (Local Neural, ONNX CPU)") == "kokoro"
    assert clean_provider_name("Piper (Local Fast Neural, CPU)") == "piper"
    assert clean_provider_name("LLM Endpoint") == "endpoint"
    assert clean_provider_name("Current Chat Endpoint (/audio/speech)") == "endpoint"
    assert clean_provider_name("OS Native (say / SAPI / spd-say)") == "system"

    assert clean_voice_name("af_bella (Kokoro US Female - Bella)") == "af_bella"
    assert clean_voice_name("en_US-lessac-medium (Piper US Female - Lessac)") == "en_US-lessac-medium"
    assert clean_voice_name("alloy (OpenAI Neutral)") == "alloy"
    assert clean_voice_name("alloy") == "alloy"


def test_clean_voice_name_parenthesized_path():
    """clean_voice_name must preserve Windows/Unix paths containing parentheses."""
    win_path = r"C:\Program Files (x86)\Piper\voices\en_US-lessac-medium.onnx"
    assert clean_voice_name(win_path) == win_path
    unix_path = "/opt/tts (voices)/piper/en_US-lessac-medium.onnx"
    assert clean_voice_name(unix_path) == unix_path
    assert clean_voice_name(r"C:\Program Files (x86)") == r"C:\Program Files (x86)"
    assert clean_voice_name("/opt/tts (voices)") == "/opt/tts (voices)"
    labeled_path = r"C:\Program Files (x86)\Piper\model.onnx (Custom Voice)"
    assert clean_voice_name(labeled_path) == r"C:\Program Files (x86)\Piper\model.onnx"


def test_get_voice_family():
    assert get_voice_family("kokoro") == "kokoro"
    assert get_voice_family("piper") == "piper"
    assert get_voice_family("system") == "system"
    assert get_voice_family("endpoint", "hexgrad/Kokoro-82M") == "kokoro"
    with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.openai.com"):
        assert get_voice_family("endpoint", "openai/tts-1") == "openai"
    with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.together.xyz"):
        assert get_voice_family("endpoint", "cartesia/sonic") == "together"
        assert get_voice_family("endpoint", "hexgrad/Kokoro-82M") == "kokoro"


def test_scoped_voice_family_validation():
    """get_scoped_tts_voice validates that a voice belongs to openrouter/together family."""
    store = {
        "audio.tts_voice_openrouter": "af_sky",  # Kokoro voice, invalid for openrouter
    }
    with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: store.get(k, d)):
        with patch("plugin.framework.config.get_current_endpoint", return_value="https://openrouter.ai/api"):
            cfg.remember_tts_supported_voices("openai/tts-1", ["alloy", "echo", "nova"])
            try:
                # Should fall back to valid voice from supported voices or family default
                voice = get_scoped_tts_voice("endpoint", "openai/tts-1")
                assert voice in ("alloy", "echo", "nova")
            finally:
                cfg._catalog_memos.clear()
                cfg._tts_supported_voices.clear()
                cfg._tts_response_format.clear()


def test_together_voice_options_read_the_cache_and_do_not_fetch():
    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()
    cfg.remember_tts_supported_voices(
        "canopylabs/orpheus-3b-0.1-ft",
        ["tara", "leah"],
    )
    try:
        with patch("plugin.framework.client.requests.sync_request") as mock_sync:
            options = voice_options_for_provider(
                "endpoint",
                "canopylabs/orpheus-3b-0.1-ft",
                endpoint="https://api.together.xyz",
            )
            mock_sync.assert_not_called()
        assert [opt["value"] for opt in options] == ["leah", "tara"]
        assert options[0]["label"] == "leah"

        with patch("plugin.framework.client.requests.sync_request") as mock_sync:
            cartesia = voice_options_for_provider(
                "endpoint",
                "cartesia/sonic",
                endpoint="https://api.together.xyz",
            )
            mock_sync.assert_not_called()
        assert cartesia == []

        with patch("plugin.framework.client.requests.sync_request") as mock_sync:
            local = voice_options_for_provider("kokoro", "hexgrad/Kokoro-82M")
            mock_sync.assert_not_called()
        assert any(opt["value"] == "af_bella" for opt in local)
        assert any(opt["label"] == "US Female - Bella" for opt in local)
    finally:
        cfg._catalog_memos.clear()
        cfg._tts_supported_voices.clear()
        cfg._tts_response_format.clear()


def test_scoped_tts_voice_persistence():
    store = {}
    with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: store.get(k, d)):
        assert get_scoped_tts_voice("kokoro") == "af_sky"
        store["audio.tts_voice_kokoro"] = "af_sarah"
        store["audio.tts_voice"] = "af_sarah"
        assert get_scoped_tts_voice("kokoro") == "af_sarah"

        assert get_scoped_tts_voice("piper") == "en_US-lessac-medium"
        store["audio.tts_voice_piper"] = "en_US-amy-medium"
        store["audio.tts_voice"] = "en_US-amy-medium"
        assert get_scoped_tts_voice("piper") == "en_US-amy-medium"

        assert get_scoped_tts_voice("kokoro") == "af_sarah"


def test_parse_tts_speed():
    assert parse_tts_speed(1) == 1.0
    assert parse_tts_speed(1.0) == 1.0
    assert parse_tts_speed("1") == 1.0
    assert parse_tts_speed("1.0") == 1.0
    assert parse_tts_speed("1.0x") == 1.0
    assert parse_tts_speed("1.0x (Normal)") == 1.0
    assert parse_tts_speed("1.1") == 1.1
    assert parse_tts_speed("1.1x") == 1.1
    assert parse_tts_speed("1.25x") == 1.25
    assert parse_tts_speed("1,5x") == 1.5
    assert parse_tts_speed("1.75x") == 1.75
    assert parse_tts_speed("2x") == 2.0
    assert parse_tts_speed("0.5") == 0.5
    assert parse_tts_speed("0.25") == 0.25
    assert parse_tts_speed("0.1") == 0.25
    assert parse_tts_speed("0") == 0.25
    assert parse_tts_speed(-2) == 0.25
    assert parse_tts_speed("abc") == 1.0
    assert parse_tts_speed(None) == 1.0
    assert parse_tts_speed("") == 1.0


def test_get_default_voice_for_locale():
    assert get_default_voice_for_locale("piper", "de_DE") == "de_DE-thorsten-medium"
    assert get_default_voice_for_locale("piper", "de") == "de_DE-thorsten-medium"
    assert get_default_voice_for_locale("piper", "nb_NO") == "no_NO-talesyntese-medium"
    assert get_default_voice_for_locale("piper", "en_US") == "en_US-lessac-medium"

    assert get_default_voice_for_locale("kokoro", "es_ES") == "ef_dora"
    assert get_default_voice_for_locale("kokoro", "en_US") == "af_sky"
    assert get_default_voice_for_locale("kokoro", "de_DE") == "af_sky"


def test_piper_default_picks_female_ahead_of_an_earlier_male():
    male = ("x.onnx", "x.onnx.json", "xx_XX", "xx_XX-bob-medium (Test Male - Bob)")
    female = ("x.onnx", "x.onnx.json", "xx_XX", "xx_XX-ann-medium (Test Female - Ann)")
    only_male = ("y.onnx", "y.onnx.json", "yy_YY", "yy_YY-carl-medium (Test Male - Carl)")
    with patch.dict(
        _PIPER_VOICE_MODELS,
        {"xx_XX-bob-medium": male, "xx_XX-ann-medium": female, "yy_YY-carl-medium": only_male},
        clear=True,
    ):
        assert get_default_voice_for_locale("piper", "xx_XX") == "xx_XX-ann-medium"
        assert get_default_voice_for_locale("piper", "yy") == "yy_YY-carl-medium"
        assert get_default_voice_for_locale("piper", "zz_ZZ") == "en_US-lessac-medium"


def test_kokoro_gap_language_uses_first_female():
    gap = list(_KOKORO_CATALOG_ITEMS) + [
        {"value": "sm_bob", "label": "sm_bob (Kokoro Swedish Male - Bob)", "lang": "sv"},
        {"value": "sf_anna", "label": "sf_anna (Kokoro Swedish Female - Anna)", "lang": "sv"},
    ]
    male_only = list(_KOKORO_CATALOG_ITEMS) + [
        {"value": "sm_bob", "label": "sm_bob (Kokoro Swedish Male - Bob)", "lang": "sv"},
    ]
    with patch("plugin.audio.tts_voices._KOKORO_CATALOG_ITEMS", gap):
        assert get_default_voice_for_locale("kokoro", "sv_SE") == "sf_anna"
        assert get_default_voice_for_locale("kokoro", "en_US") == "af_sky"
        assert get_default_voice_for_locale("kokoro", "es_ES") == "ef_dora"
    with patch("plugin.audio.tts_voices._KOKORO_CATALOG_ITEMS", male_only):
        assert get_default_voice_for_locale("kokoro", "sv") == "sm_bob"


def test_saved_scoped_voice_beats_locale_default():
    empty: dict[str, str] = {}
    with patch("plugin.framework.config.get_config", side_effect=lambda key, default=None: empty.get(key, default)):
        assert get_scoped_tts_voice("piper", locale="fr_FR") == "fr_FR-siwis-medium"

    store = {
        "audio.tts_voice_piper": "de_DE-thorsten-medium",
        "audio.tts_voice": "alloy",
    }
    with patch("plugin.framework.config.get_config", side_effect=lambda key, default=None: store.get(key, default)):
        assert get_scoped_tts_voice("piper", locale="fr_FR") == "de_DE-thorsten-medium"

    store = {
        "audio.tts_voice_kokoro": "af_sarah",
        "audio.tts_voice": "alloy",
    }
    with patch("plugin.framework.config.get_config", side_effect=lambda key, default=None: store.get(key, default)):
        assert get_scoped_tts_voice("kokoro", locale="es_ES") == "af_sarah"


def test_get_voice_catalog_locale_prioritized():
    de_catalog = get_voice_catalog("piper", "de_DE")
    assert de_catalog[0]["value"] == "de_DE-thorsten-medium"
    assert any("de_DE-thorsten_emotional-medium" == v["value"] for v in de_catalog[:3])

    fr_catalog = get_voice_catalog("piper", "fr_FR")
    assert fr_catalog[0]["value"] == "fr_FR-siwis-medium"

    es_kokoro = get_voice_catalog("kokoro", "es_ES")
    assert es_kokoro[0]["value"] == "ef_dora"

    en_catalog = get_voice_catalog("piper", "en_US")
    assert en_catalog[0]["value"] == "en_US-lessac-medium"


def test_piper_and_kokoro_voice_list_shows_parenthetical_only():
    assert catalog_voice_display_label(
        "en_US-lessac-medium (US English Female - Lessac)"
    ) == "US English Female - Lessac"
    assert catalog_voice_display_label(
        "af_heart (Kokoro US Female - Heart)"
    ) == "US Female - Heart"
    assert catalog_voice_display_label("af_heart (US Female - Heart)") == "US Female - Heart"
    assert catalog_voice_display_label("Kore") == "Kore"
    assert catalog_voice_display_label("leah") == "leah"

    kokoro = get_voice_catalog("kokoro", "en_US")
    kokoro_by = {row["value"]: row["label"] for row in kokoro}
    assert kokoro_by["af_heart"] == "US Female - Heart"
    assert "af_heart" not in kokoro_by["af_heart"]
    assert "(" not in kokoro_by["af_heart"]
    assert voice_choice_to_id("US Female - Heart", kokoro) == "af_heart"
    assert voice_choice_to_id("af_heart (Kokoro US Female - Heart)", kokoro) == "af_heart"
    assert voice_choice_to_id("af_heart", kokoro) == "af_heart"

    piper = get_voice_catalog("piper", "en_US")
    piper_by = {row["value"]: row["label"] for row in piper}
    assert piper_by["en_US-lessac-medium"] == "US English Female - Lessac"
    assert "en_US-lessac-medium" not in piper_by["en_US-lessac-medium"]
    assert voice_choice_to_id("US English Female - Lessac", piper) == "en_US-lessac-medium"
    assert voice_choice_to_id(
        "en_US-lessac-medium (US English Female - Lessac)", piper,
    ) == "en_US-lessac-medium"

    shared = "French Female - Siwis"
    assert voice_choice_to_id(shared, kokoro) == "ff_siwis"
    assert voice_choice_to_id(shared, piper) == "fr_FR-siwis-medium"

    with patch("plugin.framework.i18n._", side_effect=lambda text: {"US Female - Heart": "Amerikaans vrouwelijk - Heart"}.get(text, text)):
        assert voice_choice_to_id("Amerikaans vrouwelijk - Heart", kokoro) == "af_heart"

    assert len({row["label"] for row in kokoro}) == len(kokoro)
    assert len({row["label"] for row in piper}) == len(piper)
    for row in kokoro + piper:
        assert row["value"]
        assert "(" not in row["label"]
        assert not row["label"].casefold().startswith("kokoro ")

    openai = get_voice_catalog("openai")
    assert any(row["label"] == "alloy (OpenAI Neutral)" for row in openai)
    assert any(row["value"] == "alloy" for row in openai)


def test_voice_short_name_strips_label_suffix():
    from plugin.audio.voice_catalog import voice_short_name

    sample_id = next(iter(_PIPER_VOICE_MODELS))
    assert voice_short_name(f"{sample_id} (x)") == voice_short_name(sample_id) != sample_id


def test_settings_voice_options_match_catalog_for_provider():
    def _cfg(key, default=None):
        values = {
            "audio.tts_provider": "piper",
            "audio.tts_model": "",
        }
        return values.get(key, default)

    with patch("plugin.framework.config.get_config", side_effect=_cfg), \
         patch("plugin.framework.i18n.get_active_locale", return_value="de_DE"):
        options = settings_voice_options(None)

    assert options == get_voice_catalog("piper", "de_DE")
    assert all(opt["value"] != "af_bella" for opt in options)


def test_endpoint_voice_options_follow_cached_openrouter_voices():
    gemini = "google/gemini-2.5-flash-preview-tts"
    grok = "x-ai/grok-voice-tts-1.0"
    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()
    try:
        cfg.remember_tts_supported_voices(gemini, ["Zephyr", "Puck", "Kore"])
        assert get_voice_family("endpoint", gemini) == "openrouter"
        assert get_voice_family("endpoint", "hexgrad/Kokoro-82M") == "kokoro"
        assert get_voice_family("kokoro") == "kokoro"
        assert get_voice_family("piper") == "piper"
        assert voice_options_for_provider("endpoint", gemini) == [
            {"value": "Kore", "label": "Kore"},
            {"value": "Puck", "label": "Puck"},
            {"value": "Zephyr", "label": "Zephyr"},
        ]
        assert voice_options_for_provider("piper", "") == get_voice_catalog("piper")
        assert voice_options_for_provider("kokoro", "") == get_voice_catalog("kokoro")
        assert voice_options_for_provider("endpoint", "hexgrad/Kokoro-82M") == get_voice_catalog("kokoro")
        kokoro_labels = [row["label"] for row in get_voice_catalog("kokoro", "en_US")]
        assert kokoro_labels != sorted(kokoro_labels, key=str.casefold)
        cfg.remember_tts_supported_voices("case-model", ["nova", "Alloy", "echo"])
        assert [row["label"] for row in voice_options_for_provider("endpoint", "case-model")] == [
            "Alloy",
            "echo",
            "nova",
        ]

        store = {
            "audio.tts_voice_openrouter": "alloy",
            "audio.tts_voice": "alloy",
        }

        def _cfg(key, default=None):
            return store.get(key, default)

        with patch("plugin.framework.config.get_config", side_effect=_cfg):
            assert get_scoped_tts_voice("endpoint", gemini) == "Kore"
            store["audio.tts_voice_openrouter"] = "Puck"
            assert get_scoped_tts_voice("endpoint", gemini) == "Puck"

        cfg._tts_supported_voices.pop(gemini, None)
        assert voice_options_for_provider("endpoint", grok, endpoint="https://openrouter.ai/api") == []
        assert get_voice_family("endpoint", grok, endpoint="https://openrouter.ai/api") == "openrouter"

        cfg._catalog_memos.clear()

        cfg._tts_supported_voices.clear()

        cfg._tts_response_format.clear()
        with patch("plugin.framework.config.get_current_endpoint", return_value="https://openrouter.ai/api"):
            assert voice_options_for_provider("endpoint", gemini) == []
        with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.together.xyz"), \
             patch("plugin.framework.client.requests.sync_request") as mock_sync:
            rows = voice_options_for_provider("endpoint", "openai/tts-1")
            mock_sync.assert_not_called()
            assert rows == []
            assert get_voice_family("endpoint", "openai/tts-1") == "together"
        with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.openai.com"):
            rows = voice_options_for_provider("endpoint", "openai/tts-1")
            labels = [row["label"] for row in rows]
            assert labels == sorted(labels, key=str.casefold)
            assert labels[0].startswith("alloy")
            assert get_voice_family("endpoint", "openai/tts-1") == "openai"
    finally:
        cfg._catalog_memos.clear()
        cfg._tts_supported_voices.clear()
        cfg._tts_response_format.clear()


def test_preferred_harvested_voice_prefers_aoede_for_gemini():
    gemini = "google/gemini-2.5-flash-preview-tts"
    grok = "x-ai/grok-voice-tts-1.0"
    advertised = ["Zephyr", "Achernar", "Aoede"]
    assert _preferred_harvested_voice(gemini, advertised) == "Aoede"
    assert _preferred_harvested_voice("Google/GEMINI-2.5-flash-preview-tts", ["Zephyr", "aoede"]) == "aoede"
    assert _preferred_harvested_voice(gemini, ["Zephyr", "Puck", "Kore"]) == "Kore"
    assert _preferred_harvested_voice(grok, advertised) == "Achernar"
    assert _preferred_harvested_voice("canopylabs/orpheus-3b-0.1-ft", ["tara", "leah"]) == "leah"

    cfg._catalog_memos.clear()

    cfg._tts_supported_voices.clear()

    cfg._tts_response_format.clear()
    folded = "models/Gemini-2.5-flash-preview-tts"
    try:
        cfg.remember_tts_supported_voices(gemini, list(advertised))
        cfg.remember_tts_supported_voices(grok, list(advertised))

        def _run(model: str, store: dict[str, str]) -> str:
            with patch("plugin.framework.config.get_config", side_effect=lambda key, default=None: store.get(key, default)):
                return get_scoped_tts_voice("endpoint", model)

        missing = {"audio.tts_voice_openrouter": "alloy", "audio.tts_voice": "alloy"}
        assert _run(gemini, missing) == "Aoede"
        assert _run(grok, dict(missing)) == "Achernar"

        assert _run(gemini, {"audio.tts_voice_openrouter": "Aoede", "audio.tts_voice": "alloy"}) == "Aoede"
        assert _run(grok, {"audio.tts_voice_openrouter": "Aoede", "audio.tts_voice": "alloy"}) == "Aoede"
        assert _run(gemini, {"audio.tts_voice_openrouter": "Zephyr", "audio.tts_voice": "alloy"}) == "Zephyr"
        assert _run(gemini, {"audio.tts_voice_openrouter": "alloy", "audio.tts_voice": "Zephyr"}) == "Zephyr"

        cfg.remember_tts_supported_voices(gemini, ["Zephyr", "Puck", "Kore"])
        assert _run(gemini, missing) == "Kore"

        cfg.remember_tts_supported_voices(folded, ["Puck", "aoede"])
        assert _run(folded, {"audio.tts_voice_openrouter": "alloy", "audio.tts_voice": ""}) == "aoede"
    finally:
        cfg._catalog_memos.clear()
        cfg._tts_supported_voices.clear()
        cfg._tts_response_format.clear()


def test_all_writeragent_locales_have_piper_model_mapping():
    import os

    from plugin.audio.voice_catalog import PIPER_VOICE_MODELS

    locales_dir = os.path.join(os.path.dirname(__file__), "..", "..", "locales")
    locale_dirs = [d for d in os.listdir(locales_dir) if os.path.isdir(os.path.join(locales_dir, d))]

    for loc in locale_dirs:
        voice = get_default_voice_for_locale("piper", loc)
        assert voice in PIPER_VOICE_MODELS, f"Locale {loc} resolved to unmapped voice {voice}"


def test_cold_openrouter_gemini_no_alloy():
    gemini = "google/gemini-2.5-flash-preview-tts"
    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()
    with patch("plugin.framework.config.get_current_endpoint", return_value="https://openrouter.ai/api"), \
         patch("plugin.framework.config.get_config", return_value=""):
        ctx = resolve_voice_context("endpoint", gemini, endpoint="https://openrouter.ai/api")
        assert isinstance(ctx, VoiceContext)
        assert ctx.family == "openrouter"
        assert list(ctx.rows) == []
        assert ctx.source == "unknown"
        voice = get_scoped_tts_voice("endpoint", gemini, endpoint="https://openrouter.ai/api")
        assert voice == ""
        assert voice != "alloy"


def test_unsaved_endpoint_uses_passed_endpoint():
    with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.openai.com"):
        fam = get_voice_family("endpoint", "meta-llama/Llama-3-8B-Instruct", endpoint="https://api.together.xyz")
        assert fam == "together"
        opts = voice_options_for_provider("endpoint", "meta-llama/Llama-3-8B-Instruct", endpoint="https://api.together.xyz")
        assert opts == []


def test_together_kokoro_returns_kokoro_catalog():
    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()
    with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.together.xyz"):
        ctx = resolve_voice_context("endpoint", "hexgrad/Kokoro-82M", endpoint="https://api.together.xyz")
        assert ctx.family == "kokoro"
        assert ctx.rows == tuple(get_voice_catalog("kokoro"))


def test_together_non_kokoro_no_voices_is_editable_and_empty():
    cartesia = "cartesia/sonic"
    cfg._catalog_memos.clear()
    cfg._tts_supported_voices.clear()
    cfg._tts_response_format.clear()
    with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.together.xyz"), \
         patch("plugin.framework.config.get_config", return_value=""):
        ctx = resolve_voice_context("endpoint", cartesia, endpoint="https://api.together.xyz")
        assert ctx.family == "together"
        assert ctx.rows == ()
        assert ctx.source == "unknown"
        assert get_scoped_tts_voice("endpoint", cartesia, endpoint="https://api.together.xyz") == ""


def test_piper_locale_defaults_authoritative():
    # Patch a mapped id's label to male, but the JSON map value still wins over female scan
    de_voice = LOCALE_TO_PIPER_DEFAULT["de"]
    orig_tuple = _PIPER_VOICE_MODELS[de_voice]
    male_de = (orig_tuple[0], orig_tuple[1], orig_tuple[2], "de_DE (Male)")
    with patch.dict(_PIPER_VOICE_MODELS, {de_voice: male_de}):
        assert get_default_voice_for_locale("piper", "de_DE") == de_voice


def test_pick_voice_id_direct():
    # current valid
    opts = [{"value": "v1", "label": "Voice One"}, {"value": "v2", "label": "Voice Two"}]
    assert pick_voice_id(family="piper", model=None, options=opts, current_id="v2", stored_id="v1") == "v2"

    # stored valid when current is invalid
    assert pick_voice_id(family="piper", model=None, options=opts, current_id="invalid", stored_id="v1") == "v1"

    # empty options
    assert pick_voice_id(family="openai", model=None, options=[], current_id="custom", stored_id="stored") == "custom"
    assert pick_voice_id(family="openai", model=None, options=[], current_id="", stored_id="stored") == "stored"
    assert pick_voice_id(family="openai", model=None, options=[], current_id="", stored_id="") == ""

    # shared French label (French Female - Siwis) for Kokoro vs Piper
    kokoro_rows = get_voice_catalog("kokoro")
    piper_rows = get_voice_catalog("piper")
    siwis_piper = voice_choice_to_id("French Female - Siwis", piper_rows)
    assert siwis_piper == "fr_FR-siwis-medium"
    chosen_piper = pick_voice_id(family="piper", model=None, options=piper_rows, current_id=siwis_piper)
    assert chosen_piper == "fr_FR-siwis-medium"

    # local locale-default fallback
    assert pick_voice_id(family="kokoro", model=None, options=kokoro_rows, current_id="", stored_id="", locale="en_US") == "af_sky"

    # remote harvested order
    harvested = [{"value": "Zephyr", "label": "Zephyr"}, {"value": "Aoede", "label": "Aoede"}, {"value": "Achernar", "label": "Achernar"}]
    assert pick_voice_id(family="openrouter", model="google/gemini-2.5", options=harvested) == "Aoede"
    assert pick_voice_id(family="together", model="other", options=harvested) == "Achernar"

    # empty remote list never returns local default
    assert pick_voice_id(family="openrouter", model="gemini", options=[], current_id="", stored_id="") == ""
    assert pick_voice_id(family="together", model="cartesia", options=[], current_id="", stored_id="") == ""


def test_shown_saved_spoken_consistency():
    for fam in ("kokoro", "piper", "openai"):
        opts = get_voice_catalog(fam, "en_US")
        first_opt = opts[0]
        # Combo displays label
        display = first_opt["label"]
        # Combo selection mapped to id
        mapped_id = voice_choice_to_id(display, opts)
        # Saved id resolved via pick_voice_id
        picked = pick_voice_id(family=fam, model=None, options=opts, current_id=mapped_id)
        # Canonical id before storing
        canonical = canonical_voice_id(fam, picked)
        assert mapped_id == first_opt["value"]
        assert picked == first_opt["value"]
        assert canonical == first_opt["value"]


def test_canonical_voice_id_and_match_voice_id():
    # Saved mixed-case harvested aOeDe against ["Zephyr", "Achernar", "Aoede"] returns Aoede (for a non-Gemini model too)
    assert match_voice_id("aOeDe", ["Zephyr", "Achernar", "Aoede"]) == "Aoede"
    cfg.remember_tts_supported_voices("non-gemini-model", ["Zephyr", "Achernar", "Aoede"])
    try:
        with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: "aOeDe" if "openrouter" in k else d):
            assert get_scoped_tts_voice("endpoint", "non-gemini-model", endpoint="https://openrouter.ai/api") == "Aoede"
    finally:
        cfg._catalog_memos.clear()
        cfg._tts_supported_voices.clear()
        cfg._tts_response_format.clear()

    # Kokoro case canonicalization
    assert canonical_voice_id("kokoro", "AF_BELLA") == "af_bella"
    assert canonical_voice_id("kokoro", "Af_Bella") == "af_bella"
    assert canonical_voice_id("kokoro", "af_bella") == "af_bella"

    # Piper case canonicalization
    assert canonical_voice_id("piper", "EN_US-LESSAC-MEDIUM") == "en_US-lessac-medium"

    # Unknown free text and absolute paths are returned stripped/unchanged
    assert canonical_voice_id("openrouter", "  CustomVoice123  ") == "CustomVoice123"
    assert canonical_voice_id("piper", r"C:\Voices\custom.onnx") == r"C:\Voices\custom.onnx"
    assert canonical_voice_id("system", "/opt/voices/custom.onnx") == "/opt/voices/custom.onnx"


def test_provider_labels_and_split_display_label():
    assert get_default_voice_for_locale("Kokoro (Local Neural, ONNX CPU)", "en_US") == "af_sky"
    assert get_voice_catalog("Piper (Local Fast Neural, CPU)") == get_voice_catalog("piper")

    # split_display_label behavior for ordinary labels is unchanged
    head, inside = split_display_label("en_US-lessac-medium (US English Female - Lessac)")
    assert head == "en_US-lessac-medium"
    assert inside == "US English Female - Lessac"
    head, inside = split_display_label("plain_voice")
    assert head == "plain_voice"
    assert inside is None


def test_voice_helpers_tolerate_rows_missing_keys():
    # Rows from harvested/user data may lack "label" or "value"; must not KeyError.
    assert voice_choice_to_id("x", [{"label": "no value"}, {"value": "x"}]) == "x"
    assert pick_voice_id(family="kokoro", model=None, options=[{"label": "bad"}], current_id="", stored_id="") is not None


def test_parse_tts_speed_rejects_bool_and_non_finite():
    assert parse_tts_speed(False) == 1.0  # pins bool guard (True coerces to 1.0 either way)
    assert parse_tts_speed(True) == 1.0
    assert parse_tts_speed(float("nan")) == 1.0
    assert parse_tts_speed("nan") == 1.0
    assert parse_tts_speed("NaN") == 1.0
    assert parse_tts_speed(float("inf")) == 1.0
    assert parse_tts_speed(float("-inf")) == 1.0
    assert parse_tts_speed("inf") == 1.0
    assert parse_tts_speed("-inf") == 1.0


def test_get_voice_catalog_returns_fresh_copy():
    for fam in ("openai", "system"):
        first = get_voice_catalog(fam)
        second = get_voice_catalog(fam)
        assert first is not second
        assert first == second
        original_len = len(second)
        original_first_value = second[0]["value"]
        first[0]["value"] = "mutated"
        first.append({"value": "extra", "label": "Extra"})
        third = get_voice_catalog(fam)
        assert len(third) == original_len
        assert third[0]["value"] == original_first_value


def test_resolve_voice_context_respects_explicit_is_openrouter_flag():
    proxy = "https://proxy.example.com/v1"
    gemini = "google/gemini-2.5-flash-preview-tts"

    with patch("plugin.framework.config.get_current_endpoint", return_value=proxy):
        with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: True if k == "is_openrouter" else d):
            ctx = resolve_voice_context("endpoint", gemini, endpoint=proxy)
            assert ctx.family == "openrouter"
            assert ctx.source == "unknown"
            assert ctx.rows == ()

        with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: False if k == "is_openrouter" else d):
            ctx = resolve_voice_context("endpoint", gemini, endpoint=proxy)
            assert ctx.family == "openai"
            assert ctx.source == "catalog"
            assert ctx.rows == tuple(get_voice_catalog("openai"))

        # Different endpoint from saved one does not inherit is_openrouter flag
        other_proxy = "https://other-proxy.example.com/v1"
        with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: True if k == "is_openrouter" else d):
            ctx = resolve_voice_context("endpoint", gemini, endpoint=other_proxy)
            assert ctx.family == "openai"
            assert ctx.source == "catalog"


def test_get_scoped_tts_voice_openrouter_proxy_keeps_scoped_and_filters_generic():
    proxy = "https://proxy.example.com/v1"
    model = "openai/gpt-4o-mini-tts"
    cfg._tts_supported_voices.clear()
    cfg._catalog_memos.clear()
    try:
        with patch("plugin.framework.config.get_current_endpoint", return_value=proxy):
            store_scoped = {
                "is_openrouter": True,
                "audio.tts_voice_openrouter": "nova",
                "audio.tts_voice": "nova",
            }
            with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: store_scoped.get(k, d)):
                assert get_scoped_tts_voice("endpoint", model, endpoint=proxy) == "nova"

            store_generic = {
                "is_openrouter": True,
                "audio.tts_voice_openrouter": "",
                "audio.tts_voice": "alloy",
            }
            with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: store_generic.get(k, d)):
                assert get_scoped_tts_voice("endpoint", model, endpoint=proxy) == ""
    finally:
        cfg._tts_supported_voices.clear()
        cfg._catalog_memos.clear()


def test_get_scoped_tts_voice_keeps_path_only_for_piper():
    custom_onnx = "/home/user/models/custom.onnx"
    store = {
        "audio.tts_voice": custom_onnx,
        "audio.tts_voice_piper": "",
        "audio.tts_voice_kokoro": "",
        "audio.tts_voice_openai": "",
        "audio.tts_voice_together": "",
        "audio.tts_voice_system": "",
    }
    with patch("plugin.framework.config.get_config", side_effect=lambda k, d=None: store.get(k, d)):
        with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.openai.com/v1"):
            assert get_scoped_tts_voice("piper", locale="en_US") == custom_onnx
            assert get_scoped_tts_voice("kokoro", locale="en_US") == get_default_voice_for_locale("kokoro", "en_US")
            assert (
                get_scoped_tts_voice("endpoint", "gpt-4o-mini-tts", locale="en_US")
                == get_default_voice_for_locale("openai", "en_US")
            )
            assert get_scoped_tts_voice("system", locale="en_US") == get_default_voice_for_locale("system", "en_US")
        with patch("plugin.framework.config.get_current_endpoint", return_value="https://api.together.xyz/v1"):
            assert get_scoped_tts_voice("endpoint", "canopylabs/orpheus-3b-0.1-ft", locale="en_US") == ""
