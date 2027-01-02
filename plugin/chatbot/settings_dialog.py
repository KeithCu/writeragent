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
import logging
from typing import Any, cast

from plugin.audio.stt_service import normalize_stt_local_model, normalize_stt_provider
from plugin.audio.tts_voices import (
    clean_provider_name,
    parse_tts_speed,
    pick_voice_id,
    resolve_voice_context,
    voice_choice_to_id,
)
from plugin.framework import keystore
from plugin.framework.config import (
    api_key_field_text,
    save,
    get_config,
    get_current_endpoint,
    get_stored_grammar_model,
    is_secret_patch_key,
    migrate_secrets_to_keystore,
    validate_patch,
)
from plugin.framework.client.model_fetcher import (
    sanitize_stored_model_value,
    get_image_model,
    get_text_model,
)
from plugin.framework.i18n import N_, _
from plugin.framework.model_lru import is_model_combobox_placeholder, lru_config_key, next_lru_list
from plugin.framework.queue_executor import main
from plugin.framework.url_utils import normalize_endpoint_url
from plugin.framework.worker_pool import BackgroundHandle, run_in_background

from plugin import _manifest
from plugin.chatbot.config_ui_helpers import endpoint_from_selector_text
from plugin.chatbot.dialogs import msgbox
from plugin.chatbot.settings_fields import (
    build_module_field_specs,
    changed_config_values,
    spec_save_key,
    stored_select_value,
)
from plugin.chatbot.settings_tab_order import iter_settings_field_modules

log = logging.getLogger(__name__)

# English labels stored in image_default_aspect and mapped to image-tool enums.
# Marked with N_() so gettext extracts them while values remain English strings.
IMAGE_ASPECT_RATIO_LABELS: tuple[str, ...] = (
    N_("Square"),
    N_("Landscape (16:9)"),
    N_("Portrait (9:16)"),
    N_("Landscape (3:2)"),
    N_("Portrait (2:3)"),
)

IMAGE_ASPECT_RATIO_ENUMS: dict[str, str] = {
    "Square": "square",
    "Landscape (16:9)": "landscape_16_9",
    "Portrait (9:16)": "portrait_9_16",
    "Landscape (3:2)": "landscape_3_2",
    "Portrait (2:3)": "portrait_2_3",
}


def aspect_label_gettext(canonical: str) -> str:
    """Translated combo label for one English aspect string."""
    if canonical in IMAGE_ASPECT_RATIO_LABELS:
        return _(canonical)
    return canonical


def canonical_aspect_label(displayed: str) -> str:
    """Map combo text back to the English label stored in config and tool maps."""
    shown = (displayed or "").strip()
    if not shown:
        return "Square"
    for canonical in IMAGE_ASPECT_RATIO_LABELS:
        if shown == canonical or shown == aspect_label_gettext(canonical):
            return canonical
    return shown


def get_settings_field_specs(ctx: Any) -> list[dict[str, Any]]:
    """Return field specs for Settings dialog (single source for dialog and apply keys)."""
    current_endpoint = get_current_endpoint()
    return [
        *_get_core_field_specs(current_endpoint),
        *_get_image_field_specs(),
        *_get_module_field_specs(ctx),
    ]


def _get_core_field_specs(current_endpoint: str) -> list[dict[str, Any]]:
    return [
        {"name": "endpoint", "value": get_config("endpoint")},
        {"name": "request_timeout", "value": str(get_config("request_timeout")), "type": "int"},
        {"name": "text_model", "value": str(get_text_model())},
        {"name": "api_key", "value": api_key_field_text(current_endpoint)},
        {"name": "temperature", "value": str(get_config("temperature")), "type": "float"},
        {"name": "chat_max_tokens", "value": str(get_config("chat_max_tokens")), "type": "int"},
        {"name": "additional_instructions", "value": get_config("additional_instructions")},
    ]


def _get_image_field_specs() -> list[dict[str, Any]]:
    stored_aspect = canonical_aspect_label(get_config("image_default_aspect"))
    # The combo shows the translated label; option values stay English so Apply
    # maps the caption back to the stored string (apply_settings_result).
    aspect_options = [
        {"label": aspect_label_gettext(label), "value": label} for label in IMAGE_ASPECT_RATIO_LABELS
    ]
    return [
        {"name": "image_model", "value": str(get_image_model())},
        {"name": "image_base_size", "value": str(get_config("image_base_size")), "type": "int"},
        {
            "name": "image_default_aspect",
            "value": aspect_label_gettext(stored_aspect),
            "options": aspect_options,
        },
        {"name": "image_steps", "value": str(get_config("image_steps")), "type": "int"},
        {"name": "image_auto_gallery", "value": str(get_config("image_auto_gallery")).lower(), "type": "bool"},
        {"name": "image_insert_frame", "value": str(get_config("image_insert_frame")).lower(), "type": "bool"},
        {"name": "seed", "value": get_config("seed")},
    ]


def _get_module_field_specs(ctx: Any) -> list[dict[str, Any]]:
    field_specs = []
    # core is excluded by iter_settings_field_modules so future public core fields
    # cannot be saved without an explicit Settings control.
    for m in iter_settings_field_modules(cast("list[dict[str, Any]]", _manifest.MODULES)):
        field_specs.extend(
            build_module_field_specs(m["name"], ctx=ctx, control_ids="prefixed")
        )
    return field_specs


def effective_api_key(
    typed_key: str,
    saved_endpoint: str,
    target_endpoint: str,
    saved_key: str,
    target_key: str,
    user_edited_key: bool | None = None,
) -> str:
    """The key to use for target_endpoint.

    If the user explicitly edited the key for this target_endpoint, use it.
    If the typed key still equals the saved key for the saved_endpoint,
    it belongs to the saved_endpoint, so use the target_endpoint's saved key.
    Otherwise, if the user didn't edit it, it might be a stale custom key from
    the previous endpoint. The safe thing is to use the target's saved key unless
    user_edited_key is True.
    """
    saved_norm = normalize_endpoint_url(saved_endpoint or "")
    target_norm = normalize_endpoint_url(target_endpoint or "")
    typed = str(typed_key)

    if user_edited_key is True:
        return typed

    if target_norm == saved_norm:
        return typed

    if user_edited_key is False:
        return str(target_key or "")

    if typed == str(saved_key or ""):
        return str(target_key or "")
    return typed


def endpoint_for_slot_write(
    typed_value: str,
    saved_endpoint: str,
    target_endpoint: str,
    saved_slot_value: str,
    target_slot_value: str,
) -> str | None:
    """Normalized endpoint to store *typed_value* under, or None for no write.

    A value that still equals the slot stored for the endpoint the field
    value was loaded for belongs to that endpoint. Return None and leave
    both slots alone.
    Comparing only against the slot already stored for the URL being saved
    writes the previous host's value under the new host: typing a URL leaves
    that value in the field until the debounced refresh runs.
    A different value was typed for the URL this OK saves, including a value
    pasted and then a one-character URL correction. An unchanged value for
    the same endpoint is not a write.
    """
    eff_value = effective_api_key(
        typed_value, saved_endpoint, target_endpoint, saved_slot_value, target_slot_value
    )
    if eff_value == target_slot_value:
        return None
    return normalize_endpoint_url(target_endpoint)


_LRU_FOR_KEY: dict[str, tuple[str, bool]] = {
    "text_model": ("model_lru", True),
    "image_model": ("image_model_lru", True),
    "audio.stt_model": ("audio_model_lru", True),
    "audio.tts_model": ("tts_model_lru", True),
    "additional_instructions": ("prompt_lru", False),
    "image_base_size": ("image_base_size_lru", False),
}


def apply_settings_result(
    ctx: Any,
    result: dict[str, Any],
    field_specs: list[dict[str, Any]] | None = None,
    *,
    grammar_endpoint: str | None = None,
) -> BackgroundHandle | None:
    """Apply settings dialog result to config. Shared by Writer and Calc.

    ``field_specs`` may be the list the dialog built at open; it is rebuilt only when omitted.
    ``grammar_endpoint`` is the endpoint whose saved grammar model the box was last painted
    from, defaulting to the endpoint on disk.

    All changed fields and their LRU lists go through one ``save`` (only when
    values differ from disk or from the schema default of a missing key). When
    ``changed`` contains secret keys, ``validate_patch`` runs synchronously so
    ``ConfigValidationError`` stays on the dialog thread, and the combined
    ``save`` plus ``migrate_secrets_to_keystore`` run on a background worker;
    ``config.save`` posts ``config:changed`` back to the UI thread.

    Returns the ``BackgroundHandle`` covering the background secret save and
    migration, or ``None`` when no background work was queued.
    """
    field_specs = field_specs if field_specs is not None else get_settings_field_specs(ctx)
    field_specs_by_name = {f["name"]: f for f in field_specs}
    pending: dict[str, Any] = {}
    lru_rows: list[tuple[str, Any, str, str]] = []

    # The key field was filled for this endpoint. A newly typed URL does not
    # rebind the field, so the compare below can tell a stale secret from a
    # key the user typed for the URL being saved.
    saved_endpoint = get_current_endpoint()
    if "endpoint" in result:
        pending["endpoint"] = result["endpoint"]
        # Same normalizer validate() applies, so the API-key slot matches the
        # URL this batch will store. Do not write the endpoint early.
        current_endpoint = endpoint_from_selector_text(str(result["endpoint"] or ""))
    else:
        current_endpoint = saved_endpoint
    lru_rows.append(("endpoint", current_endpoint, "endpoint_lru", ""))

    for key, val in result.items():
        if key in ("endpoint", "api_key") or key not in field_specs_by_name:
            continue

        spec = field_specs_by_name[key]
        save_key = spec_save_key(spec, key)

        opts = spec.get("options")
        if isinstance(opts, list):
            val = stored_select_value(val, opts)

        if save_key == "audio.stt_provider":
            val = normalize_stt_provider(val)
        elif save_key == "audio.stt_local_model":
            val = normalize_stt_local_model(val)
        elif save_key == "audio.tts_provider":
            val = clean_provider_name(str(val))
        elif save_key == "audio.tts_voice":
            # The generic label match above can bind a shared parenthetical
            # (French Female - Siwis) to the provider that was current when
            # the dialog opened. Read the combo text and this result's provider.
            # Settings writes both voice keys in this save batch.
            prov = result.get("audio__tts_provider") or ""
            model = result.get("audio__tts_model") or ""
            prov_clean = clean_provider_name(str(prov))
            voice_endpoint = current_endpoint if "endpoint" in result else None
            context = resolve_voice_context(prov_clean, str(model), endpoint=voice_endpoint)
            current_id = voice_choice_to_id(str(result.get(key) or ""), context.rows)
            stored = str(get_config(f"audio.tts_voice_{context.family}") or "")
            clean_v = pick_voice_id(
                family=context.family,
                model=str(model),
                options=context.rows,
                current_id=current_id,
                stored_id=stored,
            )
            if clean_v:
                pending[f"audio.tts_voice_{context.family}"] = clean_v
                pending["audio.tts_voice"] = clean_v
            else:
                pending["audio.tts_voice"] = val
            continue
        elif save_key == "audio.tts_speed":
            spd = parse_tts_speed(val)
            # Prefer the option's own spelling: "%g" turns the presets 1.0 and 2.0 into "1x" / "2x", which are not options.
            matched_opt: str | None = None
            if isinstance(opts, list):
                for opt in opts:
                    opt_val = opt.get("value") if isinstance(opt, dict) else opt
                    if opt_val is not None and parse_tts_speed(opt_val) == spd:
                        matched_opt = str(opt_val)
                        break
            if matched_opt is not None:
                val = matched_opt
            else:
                s_val = str(val).strip()
                val = f"{spd:g}x" if s_val.endswith(("x", "X")) else f"{spd:g}"

        if save_key == "doc.grammar_proofreader_model":
            raw_str = str(val or "")
            if is_model_combobox_placeholder(raw_str):
                continue
            sanitized = sanitize_stored_model_value(raw_str)
            # One slot merged into the map under the config lock, not the whole map.
            # Untouched box text that still equals the painted endpoint's slot is not
            # written under another endpoint, and an edit, including a clear, made for
            # the endpoint being saved is written.
            grammar_ep = grammar_endpoint or saved_endpoint
            slot = endpoint_for_slot_write(
                sanitized,
                grammar_ep,
                current_endpoint,
                get_stored_grammar_model(grammar_ep),
                get_stored_grammar_model(current_endpoint),
            )
            if slot is not None:
                pending[save_key] = {slot: sanitized}
            continue

        if save_key in ("text_model", "image_model", "audio.stt_model", "audio.tts_model"):
            # Skip empty and placeholder values, and persist the sanitized
            # id — the same value the LRU path already computed. Storing
            # "(Enter API Key to load models)" or "(Connection failed)" as
            # image_model / audio.stt_model / audio.tts_model wipes the
            # configured model when the catalog cannot be listed.
            sanitized = sanitize_stored_model_value(val)
            if not sanitized:
                continue
            val = sanitized

        pending[save_key] = val
        if val and save_key in _LRU_FOR_KEY:
            lru_name, scoped = _LRU_FOR_KEY[save_key]
            if save_key not in ("text_model", "image_model") or val != str(get_config(save_key) or "").strip():
                lru_rows.append((save_key, val, lru_name, current_endpoint if scoped else ""))

    if "api_key" in result:
        typed_key = str(result["api_key"]).strip()
        # An untouched field holds its keystore ref when the key cannot be read.
        if not keystore.is_ref(typed_key):
            # One slot, not a copy of the whole map. save merges that slot
            # into the map it reads under the config lock; copying the map here
            # and replacing it in the batch would drop a key another writer
            # stores for a different endpoint between this read and that write.
            # Trim before the ref check so spaces-only text is treated as empty
            # and a padded keystore ref is still recognized and skipped. Keys
            # saved by earlier versions may hold spaces, so trim saved_endpoint
            # to match typed_key; leave current_endpoint raw so OK on the same
            # endpoint rewrites a padded stored key trimmed.
            slot = endpoint_for_slot_write(
                typed_key,
                saved_endpoint,
                current_endpoint,
                api_key_field_text(saved_endpoint).strip(),
                api_key_field_text(current_endpoint),
            )
            if slot is not None:
                pending["api_keys_by_endpoint"] = {slot: typed_key}

    # One save for all changed fields and their LRU lists, so writeragent.json
    # is written once and config:changed is emitted once (on the UI thread).
    # Calling update_lru_history afterwards would write writeragent.json again.
    changed = changed_config_values(pending, get_config)
    for save_key, val, lru_key, endpoint in lru_rows:
        if save_key in changed:
            _stage_lru(changed, val, lru_key, endpoint)
    has_secrets = any(is_secret_patch_key(k) for k in changed)
    if has_secrets:
        validate_patch(changed)
    else:
        if changed:
            save(changed)
        if not keystore.can_store():
            return None

    # Migrate only on Settings OK, not inside save(): save() also runs at startup
    # and from background savers, where migrating could pop an OS unlock prompt
    # with nobody at Settings. Run secret writes and legacy-slot migration off
    # the UI thread so a locked keyring never freezes LibreOffice.
    def _save_secrets() -> None:
        try:
            if has_secrets:
                save(changed)
            migrate_secrets_to_keystore()
        except Exception as exc:
            log.exception("Failed to save settings secrets")
            if ctx is not None:
                msg = _("Failed to save settings: {0}").format(exc)
                main.post(lambda: msgbox(ctx, _("Error"), msg))

    return run_in_background(_save_secrets, name="settings-secret-save", dedicated=True)


def _stage_lru(dest: dict[str, Any], val: Any, lru_key: str, endpoint: str) -> None:
    """Put the prepended LRU list into *dest* when it differs from disk.

    Reads through this module's ``get_config`` so a test patch of that name
    is the list this compare sees. A key already staged in *dest* is the
    current list, so two fields that share a list compose in one dict.
    """
    scoped = lru_config_key(lru_key, endpoint)
    current = dest[scoped] if scoped in dest else get_config(scoped)
    updated = next_lru_list(current, val)
    if updated is not None:
        dest[scoped] = updated
