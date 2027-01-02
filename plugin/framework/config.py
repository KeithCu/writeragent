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
"""Configuration I/O for WriterAgent.

``init_config(ctx)`` runs once at bootstrap (``MainBootstrapJob`` / ``bootstrap()``);
the config path is cached. All other I/O — ``get_config``, ``get_config_dict``,
``save``, ``get_api_config`` — does **not** take ``ctx``; use ``get_ctx()`` only for
UNO operations.

``writeragent.json`` lives under the LibreOffice user profile (Linux:
``~/.config/libreoffice/{4,24}/user/``; macOS: ``~/Library/Application Support/LibreOffice/4/user/``;
Windows: ``%APPDATA%\\LibreOffice\\4\\user\\``). LibrePy shares this same file on
purpose (venv path, session mode, timeouts). One ``.bak`` is kept per distinct
corrupt byte string; a different corrupt body adds one stamped file and does
not overwrite the first ``.bak``. If backing up a broken or non-UTF-8 file
fails, the repair is kept in memory and not written on read, and the next save
tries the backup again before writing. ``json_repair`` fixes small typos on
read.

Writes omit a key that still matches its default and prefix the file with
``//`` comment lines pointing at ``docs/writeragent-config-schema.md`` on
GitHub. Those comments are stripped on read. ``save`` does not validate,
write, or emit ``config:changed`` when the coerced value already matches the
stored value, or the schema default when that key is omitted from the file.
The default itself is not a change. If nothing changed, it does not write or emit.
Writes go through a temp file, ``fsync``, then ``os.replace``. Other files written with ``atomic_write_text`` (memory,
external editor, history JSON, harper cache) do not fsync.

Concurrency: ``save`` holds ``_config_write_lock`` (an ``RLock``) across the
JSON read, merge, validate, and file write, and never across OS keystore
calls. Patches containing secret keys take ``_secret_write_lock`` first,
validate the patch against a snapshot before any keystore write or delete,
resolve keystore writes (deferring deletes) outside ``_config_write_lock``,
commit under ``_config_write_lock`` (``_secret_write_lock`` ->
``_config_write_lock``), and run deferred keystore deletes after the commit
succeeds. ``update_config_mapping`` holds
``_config_write_lock`` across read, mutate, and commit, and forbids secret
keys; ``migrate_secrets_to_keystore`` holds ``_secret_write_lock`` across
commit and orphan deletes. Values for ``api_keys_by_endpoint``,
``reasoning_effort``, or ``doc.grammar_proofreader_model`` are slot patches
merged into the map read under the lock.
One ``config:changed`` is emitted **after** every write lock is released for
``save``, ``update_config_mapping``, and ``migrate_secrets_to_keystore``.
UI-thread saves emit inline; saves from other threads post the emit to the UI
thread with ``bound_scope=None``. A batch that changes one key emits that key.
A batch that changes more than one emits ``key=""``.

A failed load whose ``(path, st_mtime_ns, st_size)`` is unchanged is not
parsed or warned again, and ``{}`` is not cached. ``get_config`` before
``init_config`` returns schema defaults and logs one warning.
"""

# crosshair: off
from __future__ import annotations

import copy
import dataclasses
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict

if TYPE_CHECKING:
    from plugin.framework.send_cancellation import SendCancellation

from plugin.framework.client.provider_detection import canonical_model_id, is_openrouter_endpoint, is_openwebui_endpoint
from plugin.framework.errors import ConfigError, ConfigValidationError, UnoObjectError, uno_call
from plugin.framework.i18n import _
from plugin.framework.log_redaction import register_known_secret
from plugin.framework.event_bus import get_event_bus
from plugin.framework.json_utils import repair_json
from plugin.framework.queue_executor import main
from plugin.framework.uno_context import get_ctx
from plugin.framework.url_utils import normalize_endpoint_url

from plugin.framework import config_schema as _config_schema
from plugin.framework import keystore

# Debug/eval builds only; release OXTs omit the module, so the import is guarded.
_get_eval_config_override: Callable[[str], int | None] | None = None
try:
    from plugin.framework.eval_config_overrides import (
        get_eval_config_override as _get_eval_config_override,
    )
except ImportError:
    pass

# Comment header written above the JSON object. Not a config key.
CONFIG_SCHEMA_COMMENT = (
    "// Only settings that differ from defaults are stored here.\n"
    "// Full schema: https://github.com/KeithCu/writeragent/blob/master/docs/writeragent-config-schema.md\n"
)

_uno_mod: Any
try:
    import uno as _uno_impl

    _uno_mod = _uno_impl
except ImportError:
    _uno_mod = None
uno: Any = _uno_mod

log = logging.getLogger(__name__)

# --- Module constants ---

CONFIG_FILENAME = "writeragent.json"
CONFIG_BACKUP_SUFFIX = ".bak"

# Max items for all LRU lists; base names also listed in config_schema._LRU_LIST_CONFIG_KEY_PREFIXES for get_config defaults.
LRU_MAX_ITEMS = 10

_resolved_config_path = None
_config_uninitialized_warned: bool = False
# RLock: save holds this while loading/committing JSON (never across OS keystore
# calls); GET-path persist helpers take it too. Same-thread get_config during a
# nested call must not deadlock.
_config_write_lock = threading.RLock()
# Serializes secret keystore writes and legacy-slot migrations without blocking non-secret saves.
_secret_write_lock = threading.RLock()


def _resolve_config_path_from_ctx(ctx: Any) -> str:
    """Resolve writeragent.json path from a UNO component context."""
    try:
        sm = uno_call(ctx.getServiceManager, "Get ServiceManager")
        path_settings = uno_call(lambda: sm.createInstanceWithContext("com.sun.star.util.PathSettings", ctx), "Create PathSettings")
        user_config_path = uno_call(lambda: getattr(path_settings, "UserConfig", ""), "Read UserConfig path")
    except UnoObjectError as exc:
        raise ConfigError("Failed to resolve UserConfig path setting", code="CONFIG_PATH_ERROR") from exc
    if uno and user_config_path and str(user_config_path).startswith("file://"):
        user_config_path = str(uno.fileUrlToSystemPath(user_config_path))
    if not isinstance(user_config_path, str) or not user_config_path.strip():
        raise ConfigError("Invalid or missing UserConfig path setting", code="CONFIG_PATH_ERROR")
    return os.path.join(user_config_path, CONFIG_FILENAME)


def init_config(ctx: Any | None = None) -> str:
    """Resolve and cache writeragent.json path. Idempotent; call once at bootstrap."""
    global _resolved_config_path
    if ctx is not None:
        main.set_context(ctx)
    if _resolved_config_path is not None:
        return _resolved_config_path
    if ctx is None:
        if not main.is_current():
            raise ConfigError("UNO context is required to resolve config path on background thread")
        ctx = get_ctx()
    if ctx is None:
        raise ConfigError("UNO context is required to resolve config path")
    _resolved_config_path = _resolve_config_path_from_ctx(ctx)
    return _resolved_config_path


def reset_config_for_tests() -> None:
    """Clear cached config path and in-memory dict (pytest isolation, and the UNO runner when it starts a new office)."""
    global _resolved_config_path, _config_uninitialized_warned
    _resolved_config_path = None
    _config_uninitialized_warned = False
    _invalidate_config_cache()


def get_config_file_path() -> str:
    """Return the absolute path to writeragent.json."""
    if _resolved_config_path is not None:
        return _resolved_config_path
    return init_config()


def user_config_dir() -> str:
    """Return LibreOffice user config directory."""
    return os.path.dirname(get_config_file_path())


def _backup_config_file(config_file_path: str) -> str | None:
    """Copy the raw config file before repair or other destructive handling."""
    # Reuses an existing backup if it already matches the source bytes.
    if not os.path.exists(config_file_path):
        return None
    try:
        with open(config_file_path, "rb") as f:
            src_bytes = f.read()
    except OSError:
        return None

    backup_path = config_file_path + CONFIG_BACKUP_SUFFIX
    backup_dir = os.path.dirname(backup_path) or "."
    backup_base = os.path.basename(backup_path)
    try:
        entries = os.listdir(backup_dir)
    except OSError:
        entries = []
    candidates = [backup_path]
    candidates.extend(
        os.path.join(backup_dir, name)
        for name in sorted(entry for entry in entries if entry.startswith(backup_base + "."))
    )
    for cand_path in candidates:
        try:
            with open(cand_path, "rb") as f:
                if f.read() == src_bytes:
                    return cand_path
        except OSError:
            continue

    dest_path = backup_path
    if os.path.exists(backup_path):
        stamped = backup_path + "." + time.strftime("%Y%m%d%H%M%S")
        if os.path.exists(stamped):
            stamped = stamped + "." + str(time.time_ns())
        dest_path = stamped
    try:
        shutil.copy2(config_file_path, dest_path)
        log.warning("Backed up config %s to %s", config_file_path, dest_path)
        return dest_path
    except OSError:
        log.exception("Failed to backup config %s", config_file_path)
        return None


def _strip_config_comment_header(text: str) -> str:
    """Drop leading ``//`` comment lines and blank lines so json.loads can run."""
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        stripped = lines[i].lstrip(" \t")
        if stripped == "" or stripped.startswith("//"):
            i += 1
            continue
        break
    return "".join(lines[i:])


def _non_finite_to_none(_name: str) -> None:
    """json.loads parse_constant hook: read NaN / Infinity / -Infinity as null.

    The writer emits strict JSON (allow_nan=False), so a non-finite value left in
    writeragent.json would otherwise make every later save fail.
    """
    return None


def parse_config_json_text(text: str) -> dict[str, Any] | None:
    """Parse writeragent.json text, ignoring the optional ``//`` schema header."""
    try:
        data = json.loads(_strip_config_comment_header(text), parse_constant=_non_finite_to_none)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _try_repair_config_dict(text: str) -> dict[str, Any] | None:
    """Config-safe JSON repair: json strict=False and json_repair only (no literal_eval / LaTeX rewrite)."""
    stripped = _strip_config_comment_header(text)
    try:
        data = json.loads(stripped, strict=False, parse_constant=_non_finite_to_none)
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    try:
        repaired = repair_json(stripped)
        data = json.loads(repaired, strict=False, parse_constant=_non_finite_to_none)
        if isinstance(data, dict):
            return data
    except Exception:
        # json_repair can raise on input it cannot parse; any failure falls
        # through to the unrepairable path.
        log.debug("config JSON repair failed", exc_info=True)

    return None


def atomic_write_text(path: str, text: str, *, prefix: str = ".tmp-", fsync: bool = False) -> None:
    """Atomically write text to path using a temp file in the same directory and os.replace.

    When ``fsync`` is true, the file buffer is flushed and synced to disk before
    the rename so a power loss leaves either the old or the new file, never an
    empty one. The default is false because caches and history files accept
    losing the last write.
    """
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _write_config_file(config_file_path: str, data: dict[str, Any]) -> None:
    """Write config via temp file + ``os.replace`` so a process crash cannot truncate the live file.

    The temp file is fsynced before the rename, so a power loss leaves the previous
    or the new config, never an empty file. This file holds the API keys, so it is
    the one write that pays for fsync.
    """
    # Non-serializable values raise ConfigError with CONFIG_SAVE_ERROR.
    # Strict JSON; NaN in the file would make other JSON readers reject it.
    try:
        body = json.dumps(data, indent=4, allow_nan=False)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"Config value is not JSON-serializable: {e}", code="CONFIG_SAVE_ERROR") from e
    body += "\n"
    content = CONFIG_SCHEMA_COMMENT + body
    atomic_write_text(config_file_path, content, prefix=".writeragent-", fsync=True)


def _invalidate_config_cache() -> None:
    # Clear the check timestamp before data so unlocked fast-path readers
    # fall through to the lock instead of treating stale data as fresh.
    _cache.mtime_last_checked = 0.0
    _cache.data = None
    _cache.mtime = 0
    _cache.stat_id = None
    _cache.error_logged = None
    _cache.unreadable = None
    _cache.needs_backup = False


def _commit_config_write(path: str, data: dict[str, Any], *, failed: str) -> None:
    # Catch OSError only. _write_config_file raises ConfigError for a non-JSON value; wrapping that changes the message.
    try:
        _write_config_file(path, data)
        _invalidate_config_cache()
    except OSError as e:
        log.exception("Error writing to %s", path)
        raise ConfigError(f"{failed}: {e}", code="CONFIG_SAVE_ERROR") from e


def get_current_endpoint() -> str:
    """Return the current endpoint URL from config, normalized (stripped)."""
    return str(get_config("endpoint") or "").strip()


# --- Config Cache ---


@dataclasses.dataclass
class ConfigCache:
    """Encapsulates the in-memory configuration cache."""

    data: Dict[str, Any] | None = None
    mtime: float = 0
    stat_id: tuple[str, int, int] | None = None
    mtime_last_checked: float = 0.0
    error_logged: tuple[str, int, int] | tuple[str, None, None] | None = None
    # Skips repeated re-reads of an unreadable file until mtime or size changes.
    unreadable: tuple[str, int, int] | None = None
    # True when a repair/decode succeeded without a backup, so the next save retries it.
    needs_backup: bool = False


_cache = ConfigCache()


def _config_stat_info(path: str) -> tuple[tuple[str, int, int] | None, float]:
    try:
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size), st.st_mtime
    except OSError:
        return None, 0


def _remember_config_read_failure(path: str, stat_id: tuple[str, int, int] | None) -> None:
    if stat_id is not None:
        _cache.unreadable = stat_id
        log_id: tuple[str, int, int] | tuple[str, None, None] = stat_id
    else:
        log_id = (path, None, None)
    if _cache.error_logged != log_id:
        log.exception("Config error reading %s", path)
        _cache.error_logged = log_id


def _copy_config_value(value: Any) -> Any:
    """Return a copy of dict/list config values."""
    if isinstance(value, (dict, list)):
        return copy.deepcopy(value)
    return value


def _load(config_file_path: str | None = None, *, fail_on_unrepairable: bool = False) -> dict[str, Any]:
    """Load writeragent.json, rename legacy keys, repair, persist if changed, and cache."""
    global _config_uninitialized_warned
    if config_file_path is None:
        try:
            config_file_path = get_config_file_path()
        except ConfigError as exc:
            if not _config_uninitialized_warned:
                log.warning("Config read before init_config (%s); using defaults", exc)
                _config_uninitialized_warned = True
            return {}

    if not os.path.exists(config_file_path):
        return {}

    current_time = time.monotonic()
    # Writes and validation (fail_on_unrepairable=True) skip the TTL fast path
    # so they always stat the live file rather than merging onto a stale cache.
    # mtime_last_checked == 0.0 means "never checked" (or expired by callers
    # such as migrate_secrets_to_keystore); checking > 0.0 keeps that distinct
    # when time.monotonic() is still under 2.0 s shortly after boot.
    # Check the timestamp before reading data so a concurrent reload that stores
    # data before advancing mtime_last_checked cannot be observed out of order.
    if not fail_on_unrepairable and _cache.mtime_last_checked > 0.0 and (current_time - _cache.mtime_last_checked) < 2.0:
        cached = _cache.data
        if cached is not None:
            return cached

    with _config_write_lock:
        current_time = time.monotonic()
        if (
            not fail_on_unrepairable
            and _cache.data is not None
            and _cache.mtime_last_checked > 0.0
            and (current_time - _cache.mtime_last_checked) < 2.0
        ):
            return _cache.data

        stat_id, current_mtime = _config_stat_info(config_file_path)

        if stat_id is not None and stat_id == _cache.unreadable:
            _cache.mtime_last_checked = current_time
            if fail_on_unrepairable:
                raise ConfigError(
                    f"Could not read or parse {config_file_path}",
                    code="CONFIG_INVALID_FORMAT",
                    details={"path": config_file_path},
                )
            return _cache.data or {}

        if _cache.data is not None and stat_id is not None and stat_id == _cache.stat_id and current_mtime != 0:
            _cache.mtime_last_checked = current_time
            return _cache.data

        backup_path: str | None = None
        repaired_json = False
        try:
            try:
                with open(config_file_path, "r", encoding="utf-8") as f:
                    text = f.read()
            except UnicodeDecodeError:
                backup_path = _backup_config_file(config_file_path)
                with open(config_file_path, "rb") as f:
                    raw_bytes = f.read()
                text = raw_bytes.decode(json.detect_encoding(raw_bytes), errors="replace")
                repaired_json = True
                log.warning("Non-UTF-8 bytes in %s replaced on read (backup: %s)", config_file_path, backup_path or "none")
        except OSError as e:
            _remember_config_read_failure(config_file_path, stat_id)
            _cache.mtime_last_checked = current_time
            if fail_on_unrepairable:
                raise ConfigError(
                    f"Failed to read {config_file_path}: {e}",
                    code="CONFIG_READ_ERROR",
                    details={"path": config_file_path},
                ) from e
            return _cache.data or {}

        data = parse_config_json_text(text)
        if data is None:
            if backup_path is None:
                backup_path = _backup_config_file(config_file_path)
            data = _try_repair_config_dict(text)
            if data is None:
                _remember_config_read_failure(config_file_path, stat_id)
                _cache.mtime_last_checked = current_time
                if fail_on_unrepairable:
                    raise ConfigError(
                        f"Invalid JSON in {config_file_path} could not be repaired",
                        code="CONFIG_INVALID_FORMAT",
                        details={"path": config_file_path, "backup_path": backup_path},
                    )
                log.warning("Invalid JSON in %s could not be auto-repaired (backup: %s)", config_file_path, backup_path or "none")
                return _cache.data or {}
            log.info("Auto-repaired invalid JSON in %s (backup: %s)", config_file_path, backup_path)
            repaired_json = True

        raw_loaded = copy.deepcopy(data)

        # Renames, once, in load
        if "model" in data:
            m_val = str(data.pop("model") or "").strip()
            if m_val and not str(data.get("text_model") or "").strip():
                data["text_model"] = m_val

        if "stt_model" in data:
            flat_stt = data.pop("stt_model")
            dotted_stt = data.get("audio.stt_model")
            if not (isinstance(dotted_stt, str) and dotted_stt.strip()):
                if flat_stt:
                    data["audio.stt_model"] = flat_stt

        # Move the Antigravity-only key to the generic ACP model key.
        if "agent_backend.agy_model" in data:
            agy_model = data.pop("agent_backend.agy_model")
            if not str(data.get("agent_backend.model") or "").strip():
                data["agent_backend.model"] = agy_model

        # Migrate retired per-engine Vision quality keys to unified vision.quality,
        # matching the active engine so a stale key from another engine does not take over.
        old_rapid = str(data.pop("vision.rapidocr_model_size", "") or "").strip().lower()
        old_mac = str(data.pop("vision.ocrmac_recognition", "") or "").strip().lower()
        if not str(data.get("vision.quality") or "").strip():
            backend = str(data.get("vision.ocr_backend") or "").strip().lower()
            if backend == "ocrmac":
                if old_mac == "fast":
                    data["vision.quality"] = "fast"
            elif old_rapid == "tiny":
                data["vision.quality"] = "fast"
            elif old_rapid == "medium":
                data["vision.quality"] = "accurate"

        for flat_key, full_key in _config_schema.FLAT_TO_MODULE_KEY.items():
            if flat_key in ("stt_model", "model"):
                continue
            if flat_key in data:
                flat_v = data.pop(flat_key)
                if full_key not in data:
                    data[full_key] = flat_v

        # Migrate a non-empty legacy string before the per-key validate loop:
        # validate sees one key at a time without endpoint/is_openwebui and
        # resets any remaining non-dict (such as "" or whitespace) to {}.
        # Key the migrated slot by the endpoint as validation stores it,
        # normalized the same way get_stored_grammar_model reads it.
        raw_gm = data.get("doc.grammar_proofreader_model")
        if isinstance(raw_gm, str) and raw_gm.strip():
            raw_ep = str(data.get("endpoint") or "").strip()
            ep_base = raw_ep or str(_config_schema.resolve_default("endpoint") or "").strip()
            validated_ep = _config_schema.validate(
                {"endpoint": ep_base, "is_openwebui": _config_schema.as_bool(data.get("is_openwebui", False))}
            )["endpoint"]
            ep_norm = normalize_endpoint_url(validated_ep)
            if ep_norm:
                data["doc.grammar_proofreader_model"] = {ep_norm: raw_gm.strip()}

        _migrate_endpoint_keys(data)

        # Repair: validate each known key; on error use field fallback or default
        repaired: dict[str, Any] = {}
        for k, v in data.items():
            if _config_schema.is_known_config_key(k):
                try:
                    to_validate = {k: v}
                    # Only endpoint normalization reads is_openwebui; passing an invalid flag with every key fails them all and resets the whole file.
                    if k == "endpoint":
                        to_validate["is_openwebui"] = _config_schema.as_bool(data.get("is_openwebui", False))
                    single = _config_schema.validate(to_validate)
                    repaired[k] = single[k]
                except ConfigValidationError as exc:
                    schema = _config_schema.get_config_schema(k) or {}
                    fallback = None
                    if exc.details.get("reason") == "parse":
                        fallback = schema.get("parse_fallback")
                    if fallback is None:
                        fallback = schema.get("fallback")
                    if fallback is None:
                        fallback = schema.get("default")
                    log.warning("%s %r out of range or invalid; using %r (%s)", k, v, fallback, exc)
                    repaired[k] = _copy_config_value(fallback)
            else:
                repaired[k] = v

        validated = _config_schema.validate(repaired)

        to_persist = _without_defaults(validated)

        needs_backup = repaired_json and backup_path is None
        if needs_backup:
            # The file on disk is the only copy of the user's original bytes;
            # a repair can drop or replace characters.
            log.warning("Skipping config repair write for %s because backup failed", config_file_path)
        elif repaired_json or to_persist != raw_loaded:
            try:
                _write_config_file(config_file_path, to_persist)
                stat_id, current_mtime = _config_stat_info(config_file_path)
            except (OSError, ConfigError) as write_err:
                log.warning("Failed to persist coerced config: %s", write_err)

        _cache.data = to_persist
        _cache.mtime = current_mtime
        _cache.stat_id = stat_id
        _cache.error_logged = None
        _cache.unreadable = None
        _cache.needs_backup = needs_backup
        # Advance the check timestamp last so unlocked readers never observe
        # a fresh timestamp paired with pre-reload data.
        _cache.mtime_last_checked = current_time
        return to_persist


def get_config(key: str) -> Any:
    """Get a config value by key. Reads cache, schema default, or env overrides in eval builds (see eval_config_overrides). Unknown key raises."""
    if _get_eval_config_override is not None:
        override = _get_eval_config_override(key)
        if override is not None:
            return override
    cached = _load()
    if key in cached:
        return _copy_config_value(cached[key])
    default = _config_schema.resolve_default(key)
    return _copy_config_value(default)


def configured_venv_path() -> str:
    """Settings → Python venv path, stripped; "" when it is not set."""
    return str(get_config("scripting.python_venv_path") or "").strip()


def get_config_dict() -> dict[str, Any]:
    """Return a deep copy of the sparse coerced file."""
    cached = _load()
    return {k: _copy_config_value(v) for k, v in cached.items()}


def _emit_pending(
    effective: list[tuple[str, Any, Any]],
    *,
    event_key: str | None = None,
) -> None:
    """Build and emit one config:changed.

    The write helpers (``save()``, ``update_config_mapping()``, and
    ``migrate_secrets_to_keystore()``) post this to the UI thread after every
    write lock is released; under ``Policy.test_inline`` without AsyncCallback
    (or the eval harness on its designated thread) ``post()`` runs it inline on
    the caller, so ``ctx`` is taken only when ``main.is_current()``.
    """
    ctx = get_ctx() if main.is_current() else None
    keys = tuple(k for k, _new, _old in effective)
    if len(effective) == 1:
        changed, value, previous = effective[0]
        emit_key = event_key or changed
        payload: dict[str, Any] = {
            "key": emit_key,
            "value": value,
            "old_value": previous,
            "ctx": ctx,
            "keys": (emit_key,),
        }
    else:
        payload = {
            "key": "",
            "keys": keys,
            "value": None,
            "old_value": None,
            "ctx": ctx,
        }
    get_event_bus().emit("config:changed", **payload)


def _without_defaults(validated: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in validated.items() if not _config_schema.is_default_value(k, v)}


def is_secret_patch_key(key: str) -> bool:
    """True when *key* routes secret values through the OS keystore."""
    return (
        key == "api_keys_by_endpoint"
        or _config_schema.is_secret_config_key(key)
        or key in _config_schema.SECRET_ENTRY_FIELDS
    )


def _resolve_secret_patch(snapshot: dict[str, Any], patch: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Resolve secret writes against the OS keystore outside ``_config_write_lock``.

    Returns ``(resolved_patch, pending_deletes)``; callers delete
    ``pending_deletes`` only after ``_commit_patch`` writes ``writeragent.json``.
    """
    resolved: dict[str, Any] = {}
    pending_deletes: list[str] = []
    for k, v in patch.items():
        if k == "api_keys_by_endpoint" and isinstance(v, dict):
            cur = snapshot.get(k)
            cur_map = cur if isinstance(cur, dict) else {}
            slots: dict[str, Any] = {}
            for slot, secret in v.items():
                slot_key = str(slot)
                if secret is _DROP_SLOT:
                    slots[slot_key] = _DROP_SLOT
                else:
                    slots[slot_key] = _secret_to_store(
                        api_key_secret_name(slot_key),
                        cur_map.get(slot_key),
                        secret,
                        pending_deletes=pending_deletes,
                    )
            resolved[k] = slots
        elif _config_schema.is_secret_config_key(k):
            resolved[k] = _secret_to_store(k, snapshot.get(k), v, pending_deletes=pending_deletes)
        elif k in _config_schema.SECRET_ENTRY_FIELDS and isinstance(v, dict):
            resolved[k] = _merge_secret_entries(k, snapshot.get(k), v, pending_deletes=pending_deletes)
        else:
            resolved[k] = v
    return resolved, pending_deletes


def _merge_patch(loaded: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *loaded* with *patch* applied, merging slot maps."""
    merged = dict(loaded)
    for k, v in patch.items():
        if k == "api_keys_by_endpoint" and isinstance(v, dict):
            merged[k] = _apply_api_key_slots(merged.get(k, {}), v)
        elif k in ("reasoning_effort", "doc.grammar_proofreader_model") and isinstance(v, dict):
            merged[k] = _merge_endpoint_text_slots(merged.get(k, {}), v)
        else:
            merged[k] = v
    return merged


def _commit_patch(path: str, resolved: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    effective: list[tuple[str, Any, Any]] = []
    with _config_write_lock:
        loaded = _load(path, fail_on_unrepairable=True)
        merged = _merge_patch(loaded, resolved)

        validated = _config_schema.validate(merged)

        to_write = _without_defaults(validated)

        for k in resolved:
            try:
                default = _config_schema.resolve_default(k)
            except ConfigError:
                default = None
            old_val = loaded.get(k, default)
            new_val = to_write.get(k, default)
            if old_val != new_val or (k in loaded) != (k in to_write):
                effective.append((k, new_val, old_val))

        if not effective or to_write == loaded:
            return []

        if _cache.needs_backup and _backup_config_file(path) is None:
            log.warning("Backup retry failed before saving %s; writing anyway", path)

        _commit_config_write(path, to_write, failed="Failed to save config")
    return effective


def validate_patch(patch: dict[str, Any]) -> None:
    """Validate *patch* against the schema without writing disk or calling the OS keystore."""
    if not patch:
        return
    path = get_config_file_path()
    with _config_write_lock:
        loaded = _load(path, fail_on_unrepairable=True)
    _config_schema.validate(_merge_patch(loaded, patch))


def _commit_save(path: str, patch: dict[str, Any]) -> list[tuple[str, Any, Any]]:
    """Validate, route secrets, and commit *patch* to disk without emitting."""
    if not any(is_secret_patch_key(k) for k in patch):
        return _commit_patch(path, patch)
    with _secret_write_lock:
        with _config_write_lock:
            snapshot = _load(path, fail_on_unrepairable=True)
        # Reject an invalid non-secret key before any keystore write or delete so
        # a refused save leaves both the keystore and writeragent.json unchanged.
        # Secret values themselves never fail validation.
        _config_schema.validate(_merge_patch(snapshot, patch))
        resolved, pending_deletes = _resolve_secret_patch(snapshot, patch)
        effective = _commit_patch(path, resolved)
        for name in pending_deletes:
            keystore.delete_secret(name)
        return effective


def _deliver_config_changed(effective: list[tuple[str, Any, Any]], *, event_key: str | None) -> None:
    """Deliver ``config:changed`` on the UI thread; callers must not hold write locks."""
    if not effective:
        return
    # Subscribers (sidebar, grammar status, MCP routes, Calc geometric recalc, script
    # editor) touch UNO and UI state, so config:changed is delivered only on the UI
    # thread and this is the one place it is marshalled. On the UI thread subscribers run
    # before the caller returns; any other thread posts the emit and returns at once.
    # bound_scope=None: a config change is not part of a Send, so stopping the Send that
    # saved it must not drop it.
    try:
        main.post_or_run(_emit_pending, effective, event_key=event_key, bound_scope=None)
    except TimeoutError:
        # post() raises only when AsyncCallback is unavailable and its pending list is
        # full (eval harness). The file is already written; the caller cannot redo the emit.
        log.exception("config:changed not delivered: UI-thread queue unavailable")


def save(patch: dict[str, Any], *, event_key: str | None = None) -> None:
    """Save a config patch. Validate, drop defaults, write, invalidate, emit."""
    if not patch:
        return
    _deliver_config_changed(_commit_save(get_config_file_path(), patch), event_key=event_key)


# --- Per-endpoint API keys ---


def api_key_secret_name(slot: str) -> str:
    """Keystore item name for one ``api_keys_by_endpoint`` slot."""
    return f"api_key:{slot}"


def _secret_to_store(
    name: str,
    current: Any,
    new: Any,
    *,
    pending_deletes: list[str],
) -> str:
    """Route a secret write through the OS keystore, returning the JSON value to store.

    Clears append *name* to *pending_deletes* so callers delete the OS item
    only after ``_commit_patch`` writes ``writeragent.json``.
    """
    text = "" if new is None else str(new)
    if keystore.is_ref(text):
        return text
    if keystore.is_ref(current):
        # Settings shows the ref itself when the secret cannot be read, so blank is always an explicit clear.
        if not text:
            pending_deletes.append(name)
            return ""
        # An equal value keeps the existing ref so save() sees no change and skips
        # OS writes, file writes, config:changed emits, and tunnel restarts.
        if text == keystore.get_secret(name):
            return str(current)
    # Register so RedactingFormatter masks this value wherever an upstream error echoes it.
    register_known_secret(text)
    if text and keystore.can_store() and keystore.set_secret(name, text):
        return keystore.new_ref()
    return text


def _resolve_secret(name: str, raw: Any, cancel: SendCancellation | None = None) -> str:
    if keystore.is_ref(raw):
        val = keystore.get_secret(name, cancel=cancel) or ""
    else:
        val = str(raw or "")
    # Register so RedactingFormatter masks this value wherever an upstream error echoes it.
    register_known_secret(val)
    return val


def _entry_secret_name(key: str, entry_name: str, field: str) -> str:
    return f"{key}:{str(entry_name).strip()}.{field}"


def resolve_entry_secret(key: str, entry_name: str, field: str, raw: Any) -> str:
    """Return the resolved secret string for one field of a keyed config entry."""
    return _resolve_secret(_entry_secret_name(key, entry_name, field), raw)


def _merge_secret_entries(
    key: str,
    current: Any,
    new: dict[str, Any],
    *,
    pending_deletes: list[str],
) -> dict[str, Any]:
    """Route secret fields inside dict-of-dicts config entries through the OS keystore."""
    fields = _config_schema.SECRET_ENTRY_FIELDS.get(key, ())
    cur_map = current if isinstance(current, dict) else {}
    out: dict[str, Any] = {}
    written_secret_names: set[str] = set()
    for name, entry in new.items():
        if not isinstance(entry, dict):
            out[name] = entry
            continue
        old = cur_map.get(name)
        old_entry = old if isinstance(old, dict) else {}
        updated = dict(entry)
        for field in fields:
            if field not in updated and field not in old_entry:
                continue
            secret_name = _entry_secret_name(key, str(name), field)
            stored = _secret_to_store(
                secret_name,
                old_entry.get(field),
                updated.get(field),
                pending_deletes=pending_deletes,
            )
            if stored:
                updated[field] = stored
                written_secret_names.add(secret_name)
            else:
                updated.pop(field, None)
        out[name] = updated
    # Defer deleting removed entries' secrets until after _commit_patch writes
    # writeragent.json, so a failed write never leaves a dangling keystore ref.
    for old_name, old_entry in cur_map.items():
        if old_name in new or not isinstance(old_entry, dict):
            continue
        for field in fields:
            if keystore.is_ref(old_entry.get(field)):
                secret_name = _entry_secret_name(key, str(old_name), field)
                if secret_name not in written_secret_names:
                    pending_deletes.append(secret_name)
    return out


# Patch value for api_keys_by_endpoint that removes the slot instead of setting it.
_DROP_SLOT: Any = object()


def _normalize_endpoint_dict_keys(raw_map: dict[Any, Any]) -> dict[str, Any]:
    """Normalize endpoint keys in a dict map; on collision, keep the non-empty value."""
    out: dict[str, Any] = {}
    for k, v in raw_map.items():
        norm_k = normalize_endpoint_url(str(k))
        if not norm_k:
            continue
        existing_empty = norm_k in out and isinstance(out[norm_k], str) and not out[norm_k].strip()
        incoming_nonempty = isinstance(v, str) and bool(v.strip())
        if norm_k not in out or (existing_empty and incoming_nonempty):
            out[norm_k] = v
    return out


_ENDPOINT_SCOPED_LRU_PREFIXES = frozenset({"model_lru", "image_model_lru", "audio_model_lru", "tts_model_lru"})


def _migrate_endpoint_keys(data: dict[str, Any]) -> None:
    """Normalize mixed-case endpoint keys in text maps, endpoint_lru, and scoped LRU lists."""
    # Plain-text mixed-case API-key slots have no keyring item, so rename them on load
    # (even when no OS keystore is available). Keystore refs and lowercase /v1 legacy
    # slots stay under their original key for _normalized_api_key_slot_patch.
    raw_keys = data.get("api_keys_by_endpoint")
    if isinstance(raw_keys, dict):
        out_keys: dict[str, Any] = {}
        for k, v in raw_keys.items():
            k_str = str(k)
            has_upper_host = any(ch.isupper() for part in k_str.split("/", 3)[:3] for ch in part)
            target_k = (
                normalize_endpoint_url(k_str) or k_str
                if (has_upper_host and not keystore.is_ref(v))
                else k_str
            )
            existing_empty = (
                target_k in out_keys
                and isinstance(out_keys[target_k], str)
                and not out_keys[target_k].strip()
            )
            incoming_nonempty = isinstance(v, str) and bool(v.strip())
            if target_k not in out_keys or (existing_empty and incoming_nonempty):
                out_keys[target_k] = v
        data["api_keys_by_endpoint"] = out_keys

    for dict_key in ("reasoning_effort", "doc.grammar_proofreader_model"):
        if isinstance(data.get(dict_key), dict):
            data[dict_key] = _normalize_endpoint_dict_keys(data[dict_key])

    if isinstance(data.get("endpoint_lru"), list):
        data["endpoint_lru"] = list(
            dict.fromkeys(u for u in (normalize_endpoint_url(x) for x in data["endpoint_lru"]) if u)
        )

    for k in list(data.keys()):
        if "@" not in k:
            continue
        prefix, raw_ep = k.split("@", 1)
        if prefix not in _ENDPOINT_SCOPED_LRU_PREFIXES:
            continue
        norm_ep = normalize_endpoint_url(raw_ep)
        if not norm_ep:
            continue
        norm_k = f"{prefix}@{norm_ep}"
        if norm_k == k:
            continue
        raw_list = data.pop(k)
        if isinstance(raw_list, list):
            existing = data.get(norm_k)
            existing_list = existing if isinstance(existing, list) else []
            data[norm_k] = list(dict.fromkeys([*existing_list, *raw_list]))


def _apply_api_key_slots(current: Any, patch: dict[str, Any]) -> dict[str, Any]:
    """Return *current* with only the URL slots in *patch* replaced."""
    base = dict(current) if isinstance(current, dict) else {}
    for slot, secret in patch.items():
        slot_key = str(slot)
        if secret is _DROP_SLOT:
            base.pop(slot_key, None)
            continue
        base[slot_key] = secret
    return base


def _merge_endpoint_text_slots(current: Any, patch: dict[str, Any]) -> dict[str, Any]:
    base = dict(current) if isinstance(current, dict) else {}
    for slot, raw in patch.items():
        text = "" if raw is None else str(raw).strip()
        key = normalize_endpoint_url(str(slot)) or str(slot)
        if not text:
            base.pop(key, None)
        else:
            base[key] = text
    return base


def update_config_mapping(key: str, mutate: Callable[[Any], Any], *, event_key: str | None = None) -> None:
    """Read-modify-write one non-secret dict config value under ``_config_write_lock``.

    Commits under ``_config_write_lock`` and emits ``config:changed`` only after
    releasing it. Secret keys are forbidden because taking ``_secret_write_lock``
    inside ``_config_write_lock`` would invert the lock order and run keystore
    calls under the config lock.
    """
    if is_secret_patch_key(key):
        raise ConfigError(f"update_config_mapping does not support secret key {key!r}", code="CONFIG_ERROR")
    with _config_write_lock:
        # Stat the live file before reading so an external edit within the 2 s TTL is not overwritten.
        _load(get_config_file_path(), fail_on_unrepairable=True)
        current = get_config(key)
        data = dict(current) if isinstance(current, dict) else {}
        result = mutate(data)
        if isinstance(result, dict):
            data = result
        effective = _commit_patch(get_config_file_path(), {key: data})
    _deliver_config_changed(effective, event_key=event_key)


def _api_key_slot_raw(normalized_endpoint: str) -> str:
    data = get_config("api_keys_by_endpoint")
    if not isinstance(data, dict):
        return ""
    raw = data.get(normalized_endpoint)
    return raw if isinstance(raw, str) else ""


def api_key_slot_value(endpoint: Any) -> str:
    """Return the raw stored JSON value (plain text, ref, or ``""``) for *endpoint*."""
    return _api_key_slot_raw(normalize_endpoint_url(endpoint))


def get_api_key_for_endpoint(endpoint: Any, cancel: SendCancellation | None = None) -> str:
    """Return API key for the given endpoint."""
    normalized = normalize_endpoint_url(endpoint)
    return _resolve_secret(api_key_secret_name(normalized), _api_key_slot_raw(normalized), cancel=cancel)


def has_api_key_for_endpoint(endpoint: Any) -> bool:
    """True when the endpoint has a key stored, without reading the OS keystore.

    A keystore ref counts as present. Use this on the main thread (panel
    creation, gating) where a locked keyring read would block on its unlock
    prompt; read the real key only when it is about to be sent.
    """
    return bool(api_key_slot_value(endpoint))


def api_key_locked_for_endpoint(endpoint: Any) -> bool:
    """True when the endpoint's key is in the OS keystore and its last read hit a locked store."""
    normalized = normalize_endpoint_url(endpoint)
    return keystore.is_ref(_api_key_slot_raw(normalized)) and keystore.is_locked(api_key_secret_name(normalized))


def api_key_needs_keystore_read(endpoint: Any) -> bool:
    """True when *endpoint* has a ``keystore:`` ref not yet cached, so reading it would call the OS store and may open an unlock prompt."""
    normalized = normalize_endpoint_url(endpoint)
    return keystore.is_ref(_api_key_slot_raw(normalized)) and not keystore.is_cached(api_key_secret_name(normalized))


def cached_api_key_for_endpoint(endpoint: Any) -> str:
    """Return the API key for *endpoint* from plain text or cache without reading the OS."""
    normalized = normalize_endpoint_url(endpoint)
    raw = _api_key_slot_raw(normalized)
    if keystore.is_ref(raw):
        return keystore.cached_secret(api_key_secret_name(normalized)) or ""
    return raw


def _secret_field_text(name: str, raw: Any) -> str:
    # Return the raw ref when the secret cannot be read: a blank field would be
    # saved as a clear, so pressing OK for an unrelated setting would drop the saved secret.
    if keystore.is_ref(raw):
        return keystore.cached_secret(name) or str(raw)
    return str(raw or "")


def api_key_field_text(endpoint: Any) -> str:
    """Return the Settings field text for *endpoint*'s API key, falling back to its raw ref when unreadable."""
    normalized = normalize_endpoint_url(endpoint)
    return _secret_field_text(api_key_secret_name(normalized), _api_key_slot_raw(normalized))


def secret_config_field_text(key: str) -> str:
    """Return the Settings field text for a ``widget: password`` key, falling back to its raw ref when unreadable."""
    return _secret_field_text(key, get_config(key))


def entry_secret_field_text(key: str, entry_name: str, field: str, raw: Any) -> str:
    """Return the Settings field text for one keyed entry secret, falling back to its raw ref when unreadable."""
    return _secret_field_text(_entry_secret_name(key, entry_name, field), raw)


def get_secret_config(key: str) -> str:
    """Return the resolved secret string for a ``widget: password`` config key."""
    return _resolve_secret(key, get_config(key))


def _normalized_api_key_slot_patch(slots: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Patch that moves plain keys into the keystore under normalized slots.

    Keys are read back by normalized endpoint, so a legacy slot such as
    ``https://openrouter.ai/api/v1`` (normalized ``.../api``) is merged into
    its normalized slot and dropped. A legacy slot that already became an
    orphan keyring item (``api_key:<legacy>``) is adopted into the normalized
    slot when that one is empty; the orphan item names are returned so the
    caller can delete them only after the config write succeeds, leaving the
    legacy ref readable if writing fails.
    """
    patch: dict[str, Any] = {}
    orphans: list[str] = []
    for slot, val in slots.items():
        if not isinstance(val, str):
            continue
        norm = normalize_endpoint_url(slot)
        if norm == slot:
            if val and not keystore.is_ref(val) and slot not in patch:
                patch[slot] = val
            continue
        name = api_key_secret_name(slot)
        if keystore.is_ref(val):
            secret = keystore.get_secret(name)
            if secret is None and not keystore.is_confirmed_missing(name):
                continue  # Locked, failed read, or backend cannot tell locked from missing.
        else:
            secret = val
        if secret and not slots.get(norm) and norm not in patch:
            patch[norm] = secret
        if keystore.is_ref(val):
            orphans.append(name)
        patch[slot] = _DROP_SLOT
    return patch, orphans


def migrate_secrets_to_keystore() -> None:
    """Move any plain-text API keys and password config values into the OS keystore."""
    if not keystore.can_store():
        return
    effective: list[tuple[str, Any, Any]] = []
    with _secret_write_lock:
        # Expire the TTL cache so migration reads the live file rather than
        # building a patch from a 2 s-old snapshot without failing on corrupt JSON.
        with _config_write_lock:
            _cache.mtime_last_checked = 0.0
        patch: dict[str, Any] = {}
        orphans: list[str] = []
        slots = get_config("api_keys_by_endpoint")
        if isinstance(slots, dict):
            slot_patch, orphans = _normalized_api_key_slot_patch({str(k): v for k, v in slots.items()})
            if slot_patch:
                patch["api_keys_by_endpoint"] = slot_patch
        for key in _config_schema.SECRET_CONFIG_KEYS:
            val = get_config(key)
            if isinstance(val, str) and val and not keystore.is_ref(val):
                patch[key] = val
        for key, fields in _config_schema.SECRET_ENTRY_FIELDS.items():
            entries = get_config(key)
            if not isinstance(entries, dict):
                continue
            if any(
                isinstance(entry, dict)
                and isinstance(entry.get(field), str)
                and bool(entry.get(field))
                and not keystore.is_ref(entry.get(field))
                for entry in entries.values()
                for field in fields
            ):
                patch[key] = entries
        if patch:
            effective = _commit_save(get_config_file_path(), patch)
        for name in orphans:
            keystore.delete_secret(name)
    _deliver_config_changed(effective, event_key=None)


def _get_endpoint_text_slot(key: str, endpoint: Any, *, numbers: bool = False) -> str:
    data = get_config(key)
    if not isinstance(data, dict):
        return ""
    raw = data.get(normalize_endpoint_url(endpoint or ""))
    # Numbers are accepted only for reasoning effort, so the client can warn about
    # a hand-edited number; any other slot ignores a non-string value.
    if not isinstance(raw, (str, int, float) if numbers else str):
        return ""
    return str(raw).strip()


def get_reasoning_effort_for_endpoint(endpoint: Any) -> str:
    return _get_endpoint_text_slot("reasoning_effort", endpoint, numbers=True)


def set_reasoning_effort_for_endpoint(endpoint: Any, effort: Any, *, event_key: str | None = None) -> None:
    normalized = normalize_endpoint_url(endpoint)
    text = "" if effort is None else str(effort).strip()
    save({"reasoning_effort": {normalized: text}}, event_key=event_key)


def get_stored_grammar_model(endpoint: Any = None) -> str:
    """Return the stored grammar model id for *endpoint* (default: current endpoint)."""
    target = get_current_endpoint() if endpoint is None else endpoint
    return canonical_model_id(_get_endpoint_text_slot("doc.grammar_proofreader_model", target), target)


# --- Bundled API config ---


def get_api_config(*, with_api_key: bool = True) -> dict[str, Any]:
    """Build API config dict for LlmClient. Pass to LlmClient(config, ctx).

    ``with_api_key=False`` is for UI-thread callers. Reading a locked keyring
    opens an unlock prompt and blocks until the user answers, and on the UI
    thread LibreOffice stops repainting. The worker that sends the request
    calls ``fill_api_key``.
    """
    # Cycle: model_fetcher imports config at module top.
    from plugin.framework.client.model_fetcher import get_text_model

    endpoint = get_current_endpoint().rstrip("/")

    is_openwebui = is_openwebui_endpoint(endpoint, explicit_is_openwebui=get_config("is_openwebui"))
    is_openrouter = is_openrouter_endpoint(endpoint, explicit_is_openrouter=get_config("is_openrouter"))
    effort = get_reasoning_effort_for_endpoint(endpoint)

    api_config: dict[str, Any] = {
        "endpoint": endpoint,
        "model": get_text_model(),
        "is_openwebui": is_openwebui,
        "is_openrouter": is_openrouter,
        "seed": get_config("seed"),
        "request_timeout": get_config("request_timeout"),
        "chat_max_tool_rounds": get_config("chatbot.max_tool_rounds"),
        "parallel_tool_calls": get_config("parallel_tool_calls"),
    }
    if with_api_key:
        api_config["api_key"] = get_api_key_for_endpoint(endpoint)
    if effort:
        api_config["reasoning_effort"] = effort

    temp = float(get_config("temperature"))
    if temp >= 0:
        api_config["temperature"] = temp

    if is_openrouter:
        ore = get_config("openrouter_chat_extra")
        if isinstance(ore, dict) and ore:
            api_config["openrouter_chat_extra"] = ore

    return api_config


def fill_api_key(api_config: dict[str, Any], cancel: SendCancellation | None = None) -> None:
    """Read the key that ``get_api_config(with_api_key=False)`` left out; a key already present is kept.

    Call on the worker that sends the request: reading a locked keyring blocks
    until the user answers its unlock prompt. Takes the dict, not the client,
    because a shared client's ``config`` can be replaced while the prompt is open.
    """
    if "api_key" not in api_config:
        api_config["api_key"] = get_api_key_for_endpoint(api_config.get("endpoint"), cancel=cancel)


def validate_api_config(api_config: dict[str, Any]) -> tuple[bool, str]:
    """Validate API config dict (from get_api_config). Returns (ok: bool, error_message: str)."""
    endpoint = (api_config.get("endpoint") or "").strip()
    if not endpoint:
        return (False, _("Please set Endpoint in Settings."))
    model = (api_config.get("model") or "").strip()
    if not model:
        return (False, _("Please set Model in Settings."))
    try:
        # Bundle boundary: model_lru is absent from the LibrePy bundle.
        from plugin.framework.model_lru import is_model_combobox_placeholder
    except ImportError:
        return (True, "")

    if is_model_combobox_placeholder(model):
        return (False, _("Please select a valid model in Settings (not a placeholder)."))
    return (True, "")
