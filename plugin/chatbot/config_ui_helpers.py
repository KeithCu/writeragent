"""
UI population helpers for LibreOffice dialogs and Settings.
"""
from typing import Any
from plugin.framework.config import (
    get_config,
    save,
    get_current_endpoint,
    has_api_key_for_endpoint,
    get_reasoning_effort_for_endpoint,
    set_reasoning_effort_for_endpoint,
)
from plugin.framework.client.auth import provider_requires_api_key, provider_requires_slug_model_id
from plugin.framework.client.provider_detection import canonical_model_id, get_provider_from_endpoint
from plugin.framework.client.model_fetcher import (
    get_image_model,
    get_text_model,
    get_stt_model,
    get_tts_model,
    ENDPOINT_PRESETS,
)
from plugin.chatbot.dialogs import set_combo_items, set_control_text
from plugin.framework.url_utils import normalize_endpoint_url
from plugin.framework.default_models import (
    DEFAULT_MODELS,
    catalog_id_matches,
    get_provider_defaults,
    merge_provider_default_models,
    together_speech_ids,
)
from plugin.framework.client.model_fetcher import filter_fetched_models, endpoint_url_suitable_for_v1_models_fetch
from plugin.framework.model_lru import (
    MODEL_PLACEHOLDER_CONN_FAILED,
    MODEL_PLACEHOLDER_ENTER_KEY,
    MODEL_PLACEHOLDER_NO_IMAGE,
    is_model_combobox_placeholder,
    drop_typed_partials,
    sanitize_model_combobox_value,
    lru_config_key,
    next_model_lru_list,
)


def _prefer_openrouter_api_id(to_show: list[str], api_id: str) -> None:
    """Insert ``api_id``, collapsing case-only duplicates onto that spelling."""
    folded = api_id.casefold()
    replaced = False
    kept: list[str] = []
    for mid in to_show:
        if mid.casefold() == folded:
            if not replaced:
                kept.append(api_id)
                replaced = True
            continue
        kept.append(mid)
    if not replaced:
        kept.append(api_id)
    to_show[:] = kept


def _is_model_id_associated_with_other_provider(model_id: str, current_provider: str | None) -> bool:
    """True if model_id is a known default for SOME provider, but NOT the current_provider.

    This helps filter out 'sticky' models from a previous endpoint (e.g. Gemini appearing
    in a Z.ai dropdown) when a remote fetch fails.
    """
    if not model_id or not current_provider:
        return False


    # Check if this model ID is mapped to ANY provider in our catalog
    is_known_elsewhere = False
    is_known_here = False

    for m in DEFAULT_MODELS:
        ids = m.get("ids", {})
        for pid, mid in ids.items():
            if not catalog_id_matches(pid if pid == "openrouter" else None, str(mid), model_id):
                continue
            if pid == current_provider:
                is_known_here = True
            else:
                is_known_elsewhere = True

    # If it's a known model for others but NOT known for us, it's probably a 'stray'
    return is_known_elsewhere and not is_known_here


# These endpoints serve arbitrary model IDs: LM Studio and Ollama serve whatever is
# installed locally, and the Hugging Face router serves Hub repo IDs that other
# providers' catalog rows also use. Their models are therefore not stray-filtered
# against DEFAULT_MODELS.
_OPEN_CATALOG_PROVIDERS: frozenset[str] = frozenset({"ollama", "lmstudio", "huggingface"})
# Among the known hosted providers, only Google serves bare gemini-/imagen- and models/ ids.
_GOOGLE_ID_PREFIXES: tuple[str, ...] = ("models/", "gemini-", "imagen-")


def _is_incompatible_model_for_provider(
    model_id: str,
    provider: str | None,
    *,
    allow_other_provider: bool = False,
) -> bool:
    """True when model_id should not appear on this provider's combobox."""
    if not model_id or not provider:
        return False
    if provider not in _OPEN_CATALOG_PROVIDERS:
        if provider != "google" and model_id.startswith(_GOOGLE_ID_PREFIXES):
            return True
        if not allow_other_provider and _is_model_id_associated_with_other_provider(model_id, provider):
            return True
    if provider_requires_slug_model_id(provider) and "/" not in model_id:
        return True
    return False


def _filter_models_for_provider(
    models: list[str],
    provider: str | None,
    endpoint_models: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    return [
        mid
        for mid in models
        if not _is_incompatible_model_for_provider(
            mid, provider, allow_other_provider=mid in endpoint_models
        )
    ]


# These getters are bound at import time, so patching get_text_model/get_image_model/
# get_stt_model/get_tts_model on model_fetcher later has no effect here; patch this table instead.
_REQ_CAP_DEFAULTS = {
    "text": ("text_model", get_text_model),
    "image": ("image_model", get_image_model),
    "audio": ("stt_model", get_stt_model),
    "tts": ("tts_model", get_tts_model),
}


def _resolve_display_model_for_combobox(
    curr_val_str: str,
    is_incompatible: bool,
    to_show: list[str],
    provider: str | None,
    req_cap: str,
) -> str:
    """Pick combobox display value: keep valid current, else curated default, else first item."""
    if curr_val_str and not is_incompatible:
        return curr_val_str
    if not to_show:
        return ""
    first = to_show[0]
    if is_model_combobox_placeholder(first):
        return first

    preferred = ""
    if provider and req_cap in _REQ_CAP_DEFAULTS:
        key = _REQ_CAP_DEFAULTS[req_cap][0]
        preferred = str(get_provider_defaults(provider).get(key, "") or "").strip()

    if preferred:
        for mid in to_show:
            if provider == "openrouter":
                from plugin.framework.openrouter_model_id import openrouter_model_ids_equivalent

                case_same = mid.casefold() == preferred.casefold()
                if openrouter_model_ids_equivalent(mid, preferred) or case_same:
                    # Speech-list spelling wins when the catalog id is not listed.
                    return preferred if preferred in to_show else mid
            elif mid == preferred:
                return mid

    return first


def override_has_key(api_key_override: str | None, endpoint: str) -> bool:
    """True when the override is non-empty, or (when None) the endpoint has a saved key.

    Presence only: a keystore ref counts as a key without reading the OS
    keyring. This runs on the main thread during panel creation, where a
    locked keyring read blocks LibreOffice until its unlock prompt is answered.
    """
    if api_key_override is not None:
        return bool(str(api_key_override).strip())
    return has_api_key_for_endpoint(endpoint)


# Free-text LRU lists (prompts, image base sizes)—not model-id comboboxes.
_PLAIN_LRU_KEYS: frozenset[str] = frozenset({"prompt_lru", "image_base_size_lru"})


def populate_combobox_with_lru(
    ctrl: Any,
    current_val: Any,
    lru_key: str,
    endpoint: str,
    *,
    remote_models: list[str] | None = None,
    api_key_override: str | None = None,
    keep_text: bool = False,
    keep_blank: bool = False,
) -> str:
    """Populate a combobox with values from an endpoint-scoped LRU list.

    Merges relevant default models based on the capability inferred from lru_key.
    Never fetches a catalog. Returns the value set.

    remote_models: catalog ids the caller already holds; None fills from LRU plus
        provider defaults.
    api_key_override: live Settings field value; wins over saved config for auth gating.
    keep_text: when True and not auth_blocked, replace only the list items and leave
        the box text and caret alone (an empty list still clears the box; the list is
        never empty here when *endpoint* is set).
    keep_blank: when True and not auth_blocked, leave an empty *current_val* blank
        instead of substituting the LRU head, provider default, or global model.
    """
    scoped_key = lru_config_key(lru_key, endpoint)
    lru = get_config(scoped_key)
    if not isinstance(lru, list):
        lru = []

    if lru_key in _PLAIN_LRU_KEYS:
        curr_val_str = str(current_val or "").strip()
        items = [str(m).strip() for m in lru if str(m).strip()]
        if curr_val_str and curr_val_str not in items:
            items.insert(0, curr_val_str)
        set_combo_items(ctrl, items, curr_val_str)
        return curr_val_str

    if endpoint and not endpoint_url_suitable_for_v1_models_fetch(endpoint):
        provider = None
    else:
        provider = get_provider_from_endpoint(endpoint)
    req_cap = (
        "tts"
        if "tts" in lru_key.lower()
        else "image"
        if "image" in lru_key.lower()
        else "audio"
        if "audio" in lru_key.lower() or "stt" in lru_key.lower()
        else "text"
    )
    has_key = override_has_key(api_key_override, endpoint)
    auth_blocked = bool(provider and provider_requires_api_key(provider) and not has_key and remote_models is None)

    curr_val_str = sanitize_model_combobox_value(current_val)
    # get_config LRU values are JSON-shaped; normalize to str ids for the filter.
    lru_clean = drop_typed_partials(
        list(dict.fromkeys(canonical_model_id(str(m), endpoint) for m in lru if not is_model_combobox_placeholder(str(m))))
    )
    # Ids that belong to this endpoint even if DEFAULT_MODELS lists them only under
    # another provider: its catalog, or its own recent list until the catalog
    # arrives. The current model counts too when it is saved per endpoint
    # (keep_blank callers) or while there is no catalog: nothing shows yet that the
    # endpoint lacks it, and callers save the shown id, so a substitute would
    # overwrite the user's choice. The slug-format and Google-prefix rules still apply.
    endpoint_models: set[str] = set(lru_clean if remote_models is None else remote_models)
    if curr_val_str and (keep_blank or remote_models is None):
        endpoint_models.add(canonical_model_id(curr_val_str, endpoint))

    to_show: list[str] = []
    lru_head = ""
    if not auth_blocked:
        to_show = _filter_models_for_provider(lru_clean, provider, endpoint_models)
        lru_head = to_show[0] if to_show else ""

        fetched_models: list[str] | None = None
        if remote_models is not None:
            # Together GET /v1/models has no speech type. Keep catalog TTS/STT
            # ids and any remote id in those families; drop the chat catalog.
            # OpenRouter callers pass modality-filtered ids (output_modalities=
            # speech or transcription). output_modalities=audio is not TTS.
            if provider == "together" and req_cap in ("audio", "tts"):
                kind = "tts" if req_cap == "tts" else "stt"
                fetched_models = together_speech_ids(kind, remote_models)
            else:
                fetched_models = remote_models

        if fetched_models is not None:
            # Image remote_models from fetch_available_image_models are already metadata-curated
            # (OpenRouter architecture / Together type=image). Re-running slug keywords strips
            # ids like google/gemini-2.5-flash-image that lack flux/sdxl/imagen substrings.
            # OpenRouter speech/transcription ids are already filtered by the
            # Models API. Slug keywords drop rows such as microsoft/mai-voice-2.
            modality_list = provider == "openrouter" and req_cap in ("tts", "audio")
            # Together speech ids are already the serverless catalog (+ prefixes).
            together_audio = provider == "together" and req_cap in ("tts", "audio")
            if req_cap == "image" or modality_list or together_audio:
                filtered = list(fetched_models)
            else:
                filtered = filter_fetched_models(fetched_models, req_cap)
            for mid in _filter_models_for_provider(filtered, provider, endpoint_models):
                if modality_list:
                    _prefer_openrouter_api_id(to_show, mid)
                elif mid not in to_show:
                    to_show.append(mid)

        if provider:
            merge_provider_default_models(to_show, provider, req_cap)

        if provider == "openrouter" and req_cap == "text" and "openrouter/free" in to_show:
            to_show.remove("openrouter/free")
            to_show.insert(0, "openrouter/free")

    stay_blank = keep_blank and not curr_val_str and not auth_blocked
    if not auth_blocked and not curr_val_str and not keep_blank and req_cap in _REQ_CAP_DEFAULTS:
        if req_cap == "text":
            # After an endpoint switch, use this endpoint's last-used model (the
            # LRU is scoped per endpoint, newest first) before the provider default.
            if lru_head:
                curr_val_str = lru_head

        cfg_key, fetcher = _REQ_CAP_DEFAULTS[req_cap]
        if not curr_val_str and provider:
            curr_val_str = str(get_provider_defaults(provider).get(cfg_key, "") or "").strip()
        if not curr_val_str:
            curr_val_str = sanitize_model_combobox_value(str(fetcher() or ""))

    curr_val_str = canonical_model_id(curr_val_str, endpoint)
    is_incompatible = _is_incompatible_model_for_provider(
        curr_val_str, provider, allow_other_provider=curr_val_str in endpoint_models
    )
    if auth_blocked:
        curr_val_str = ""
        is_incompatible = True

    if curr_val_str and not is_incompatible:
        if provider == "openrouter" and req_cap in ("tts", "audio"):
            folded = curr_val_str.casefold()
            listed = next((mid for mid in to_show if mid.casefold() == folded), None)
            if listed is None:
                to_show.insert(0, curr_val_str)
            else:
                # Saved catalog casing (hexgrad/Kokoro-82M) vs the speech-list id.
                curr_val_str = listed
        elif curr_val_str not in to_show:
            to_show.insert(0, curr_val_str)

    to_show = [
        m
        for m in _filter_models_for_provider(to_show, provider, endpoint_models)
        if not is_model_combobox_placeholder(m)
    ]

    # If the list is empty (no catalog and no defaults), add a helpful placeholder
    if not to_show:
        from plugin.framework.i18n import _
        # prompt_lru / image_base_size_lru use endpoint="" — no /v1/models fetch attempted.
        if endpoint:
            # Key presence (not remote_models) gates the API-key placeholder because
            # the sidebar populates before its off-thread catalog fetch finishes.
            if provider and provider_requires_api_key(provider) and not has_key:
                to_show.append(_(MODEL_PLACEHOLDER_ENTER_KEY))
            elif req_cap == "image" and remote_models is not None:
                to_show.append(_(MODEL_PLACEHOLDER_NO_IMAGE))
            else:
                to_show.append(_(MODEL_PLACEHOLDER_CONN_FAILED))

    display_val = "" if stay_blank else _resolve_display_model_for_combobox(curr_val_str, is_incompatible, to_show, provider, req_cap)
    # Passing no selected text leaves the box alone; setting text, even back to
    # the typed value, moves the caret to 0 (vcl Edit::SetText).
    set_combo_items(ctrl, to_show, "" if keep_text and not auth_blocked else display_val)
    if stay_blank and not keep_text:
        set_control_text(ctrl, "")
    return display_val


def _sync_sidebar_model(
    ctrl: Any,
    model_key: str,
    lru_base: str,
    get_current_model: Any,
) -> str | None:
    if not ctrl or not hasattr(ctrl, "getText"):
        return None
    txt = sanitize_model_combobox_value(str(ctrl.getText() or ""))
    if not txt:
        return None

    patch: dict[str, Any] = {}
    if txt != get_current_model():
        patch[model_key] = txt

    lru_key = lru_config_key(lru_base, get_current_endpoint())
    updated = next_model_lru_list(get_config(lru_key), txt)
    if updated is not None:
        patch[lru_key] = updated

    if patch:
        save(patch)
    return txt


def sync_sidebar_image_model(ctrl: Any) -> str | None:
    """Commit sidebar image model combobox text to image_model and image_model_lru (item select, focus lost, Send)."""
    return _sync_sidebar_model(ctrl, "image_model", "image_model_lru", get_image_model)


def sync_sidebar_text_model(ctrl: Any) -> str | None:
    """Commit sidebar chat model combobox text to text_model and model_lru (item select, focus lost, Send)."""
    return _sync_sidebar_model(ctrl, "text_model", "model_lru", get_text_model)


def endpoint_from_selector_text(text: Any) -> str:
    """Resolve combobox text to endpoint URL. If text is a preset label, return its URL; else return normalized text."""
    if not text or not isinstance(text, str):
        return ""
    t = text.strip()
    for label, url in ENDPOINT_PRESETS:
        if label == t:
            return normalize_endpoint_url(url)
    return normalize_endpoint_url(t)

def populate_endpoint_selector(ctrl: Any, current_endpoint: Any) -> None:
    """Populate endpoint combobox: preset labels first, then endpoint_lru URLs. Combobox text = URL (visible and editable)."""
    if not ctrl:
        return
    current_url = normalize_endpoint_url(current_endpoint or "")

    preset_labels = [label for label, _unused in ENDPOINT_PRESETS]
    lru = get_config("endpoint_lru")
    if not isinstance(lru, list):
        lru = []

    preset_urls_normalized = {normalize_endpoint_url(p[1]) for p in ENDPOINT_PRESETS}
    to_show = list(preset_labels)
    for url in lru:
        u = normalize_endpoint_url(url)
        if not u or u in preset_urls_normalized:
            continue
        if u not in to_show:
            to_show.append(u)
    # Ensure current URL is in list when it's custom (not a preset)
    if current_url and current_url not in preset_urls_normalized and current_url not in to_show:
        to_show.append(current_url)

    set_combo_items(ctrl, to_show, current_url)


def populate_image_model_selector(
    ctrl: Any,
    override_endpoint: str | None = None,
    *,
    remote_models: list[str] | None = None,
    api_key_override: str | None = None,
    keep_text: bool = False,
) -> str:
    """Adaptive population of image model selector (ComboBox) for endpoint generation."""
    if not ctrl:
        return ""
    current_image_model = get_image_model()
    endpoint = override_endpoint if override_endpoint is not None else get_current_endpoint()
    return populate_combobox_with_lru(
        ctrl,
        current_image_model,
        "image_model_lru",
        endpoint,
        remote_models=remote_models,
        api_key_override=api_key_override,
        keep_text=keep_text,
    )


REASONING_EFFORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("default", ""),
    ("lo", "low"),
    ("med", "medium"),
    ("hi", "high"),
    ("xhi", "xhigh"),
    ("max", "max"),
)

REASONING_EFFORT_DISPLAY_LABELS: tuple[str, ...] = tuple(disp for disp, _val in REASONING_EFFORT_OPTIONS)


def reasoning_effort_to_display(effort: str | None) -> str:
    """Map stored effort level ('', 'low', 'medium', 'high', 'xhigh', 'max') to short display label ('default', 'lo', ...)."""
    return {val: disp for disp, val in REASONING_EFFORT_OPTIONS}.get((effort or "").strip(), "default")


def display_to_reasoning_effort(label: str | None) -> str:
    """Map short display label ('default', 'lo', ...) back to stored effort level ('', 'low', ...)."""
    return dict(REASONING_EFFORT_OPTIONS).get((label or "").strip(), "")


def set_reasoning_effort_selector_value(ctrl: Any, label: str) -> None:
    if ctrl is None:
        return
    if hasattr(ctrl, "setText"):
        ctrl.setText(label)
    if hasattr(ctrl, "selectItem"):
        ctrl.selectItem(label, True)
    elif hasattr(ctrl, "selectItemPos") and hasattr(ctrl, "getItems"):
        items = list(ctrl.getItems())
        if label in items:
            ctrl.selectItemPos(items.index(label), True)


def get_reasoning_effort_selector_value(ctrl: Any) -> str:
    if ctrl is None:
        return "default"
    if hasattr(ctrl, "getText"):
        txt = ctrl.getText()
        if txt:
            return str(txt).strip()
    if hasattr(ctrl, "getSelectedItem"):
        sel = ctrl.getSelectedItem()
        if sel:
            return str(sel).strip()
    return "default"


def populate_reasoning_effort_selector(ctrl: Any, endpoint: str | None = None) -> None:
    """Populate reasoning effort selector items ('default', 'lo', ...) and select the current endpoint's saved level."""
    if ctrl is None:
        return
    target_endpoint = endpoint if endpoint is not None else get_current_endpoint()
    stored_effort = get_reasoning_effort_for_endpoint(target_endpoint)
    display_label = reasoning_effort_to_display(stored_effort)
    set_combo_items(ctrl, REASONING_EFFORT_DISPLAY_LABELS, display_label)
    set_reasoning_effort_selector_value(ctrl, display_label)


def sync_sidebar_reasoning_effort(ctrl: Any) -> None:
    """Read the sidebar reasoning effort selector and persist changes for the current endpoint."""
    if ctrl is None:
        return

    endpoint = get_current_endpoint()
    display_val = get_reasoning_effort_selector_value(ctrl)
    effort_val = display_to_reasoning_effort(display_val)
    current_stored = get_reasoning_effort_for_endpoint(endpoint)
    if effort_val != current_stored:
        set_reasoning_effort_for_endpoint(endpoint, effort_val)
