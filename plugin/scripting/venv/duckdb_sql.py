# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted venv DuckDB SQL compute (folder read-only) — runs in user venv worker.

CSV/Parquet/JSON (direct) + sibling .xlsx/.xls/.ods via host LO import
(preloaded grids) + multi-table catalog. One in-memory DuckDB per
shared-kernel workbook session (``calc:`` / ``rps:`` / ``notebook:``) until
Reset Python Session. Isolated / chat trusted actions stay per-request.

Host always resolves scoped_dir and validates. Read-only policy (no disk/network
writes/attach/export). Result rows are capped at ``MAX_TABLE_ROWS``. Callers
must treat ``truncated`` / ``warning`` / ``flags`` as user-visible — a short
``rows`` list is not the full set.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import Any

from plugin.scripting.calc_functions_common import (
    ANALYSIS_DATA_TABLE_ROWS as MAX_TABLE_ROWS,
)
from plugin.scripting.session_key import (
    PERSISTABLE_KINDS,
    SessionKey,
)
from plugin.scripting.venv.coerce import (
    resolve_df,
    table_from_df,
)
from plugin.scripting.venv.results import error_result
from plugin.scripting.venv.trusted_dispatch import (
    ok_result,
)

log = logging.getLogger(__name__)

# Direct DuckDB binders (venv). Sibling .xlsx/.xls/.ods stay on the host LO import path.
FLAT_CSV_EXTS = (".csv", ".tsv")
FLAT_PARQUET_EXTS = (".parquet",)
FLAT_JSON_EXTS = (".json", ".jsonl", ".ndjson")
FLAT_FILE_EXTS = FLAT_CSV_EXTS + FLAT_PARQUET_EXTS + FLAT_JSON_EXTS

_READONLY_VIOLATION_MESSAGE = "SQL contains write, attach, or path escape"


# One exception type for a flat-file failure and a read-only violation.
# The code stays on the instance, and callers catch RuntimeError.
class SqlError(RuntimeError):
    """Typed SQL failure so query_folder_sql / run_sql can return a stable code."""

    code: str

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _require_duckdb(helper: str = "duckdb_sql") -> Any:
    """Import duckdb or raise SqlError('MISSING_PACKAGE', ...)."""
    try:
        import duckdb  # type: ignore[import-not-found]

        return duckdb
    except ImportError as exc:
        raise SqlError("MISSING_PACKAGE", f"duckdb is required for {helper}.") from exc


_DUCKDB_VERSION: tuple[int, ...] | None = None


def _duckdb_version_tuple() -> tuple[int, ...]:
    global _DUCKDB_VERSION
    if _DUCKDB_VERSION is not None:
        return _DUCKDB_VERSION
    duckdb = _require_duckdb()
    raw_ver = str(duckdb.__version__)
    parts = raw_ver.split(".")[:2]
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        _DUCKDB_VERSION = (int(parts[0]), int(parts[1]))
    else:
        log.warning("Unparsable DuckDB version: %r", raw_ver)
        _DUCKDB_VERSION = (0, 0)
    return _DUCKDB_VERSION


def _is_duckdb_error(exc: BaseException) -> bool:
    return isinstance(exc, _require_duckdb().Error)


def _flat_ext(path: str) -> str:
    return os.path.splitext(path)[1].lower()


def unsupported_flat_type_message(filename: str, ext: str) -> str:
    shown = ext or "(no extension)"
    direct = ", ".join(FLAT_FILE_EXTS)
    return (
        f"Unsupported folder file type {shown} for {filename!r}. "
        f"Direct DuckDB reads: {direct}. "
        f"Spreadsheets (.xlsx, .xls, .ods) use the LibreOffice import path."
    )


def _assert_under_scoped_dir(scoped_dir: str, path: str) -> str:
    base = os.path.realpath(scoped_dir)
    rp = os.path.realpath(path)
    if rp == base or not rp.startswith(base + os.sep):
        raise SqlError(
            "READONLY_VIOLATION",
            f"path outside scoped_dir: {os.path.basename(path)}",
        )
    return rp


def resolve_flat_file_path(scoped_dir: str, spec: str) -> str:
    """Resolve a caller file spec to a real path under *scoped_dir*.

    Only the basename is used (host/LLM cannot pass ``../`` escapes). Missing
    and unsupported types fail loud — do not skip and let SQL look like a
    missing ``FROM``.
    """
    if not scoped_dir or not os.path.isdir(scoped_dir):
        raise SqlError("MISSING_SCOPED_DIR", "scoped_dir must be an existing directory")
    raw = str(spec).strip()
    if not raw:
        raise SqlError("MISSING_FILE", "file spec is empty")
    normalized = raw.replace("\\", "/")
    if any(part == ".." for part in normalized.split("/")):
        raise SqlError("READONLY_VIOLATION", f"file spec escapes scoped_dir: {raw}")
    bn = os.path.basename(raw)
    if not bn or bn in (".", ".."):
        raise SqlError("READONLY_VIOLATION", f"invalid file spec {raw!r}")
    ext = _flat_ext(bn)
    if ext not in FLAT_FILE_EXTS:
        raise SqlError("UNSUPPORTED_FILE_TYPE", unsupported_flat_type_message(bn, ext))
    candidate = os.path.join(os.path.realpath(scoped_dir), bn)
    if not os.path.isfile(candidate):
        raise SqlError(
            "MISSING_FILE",
            f"Folder file {bn!r} was not found under the document folder",
        )
    return _assert_under_scoped_dir(scoped_dir, candidate)


def _read_flat_relation(con: Any, path: str) -> Any:
    """Bind a scoped flat file with the DuckDB reader that matches its suffix.

    Pick the reader by file suffix so Parquet/JSON paths are not misread as CSV.
    """
    ext = _flat_ext(path)
    if ext in FLAT_CSV_EXTS:
        return con.read_csv(path)
    if ext in FLAT_PARQUET_EXTS:
        return con.read_parquet(path)
    if ext in FLAT_JSON_EXTS:
        # jsonl/ndjson are newline-delimited; .json is auto (array or ndjson).
        if ext in (".jsonl", ".ndjson"):
            return con.read_json(path, format="newline_delimited")
        return con.read_json(path)
    raise SqlError("UNSUPPORTED_FILE_TYPE", unsupported_flat_type_message(os.path.basename(path), ext))


_SESSION_CONNECTIONS: dict[str, Any] = {}
_SESSION_LOCK = threading.Lock()  # Lock order: venv_sandbox.SESSIONS._lock before this lock.


def persistable_duckdb_session_id(session_id: str | None) -> str | None:
    """Return the cache key for a shared-kernel session, or ``None`` (per-request).

    ``calc:…:init`` shares the workbook key so an init script and ``=PY()``
    cells see the same catalog. Isolated executes pass no cell ``session_id``.
    """
    sid = (session_id or "").strip()
    if not sid:
        return None
    parsed = SessionKey.parse(sid)
    if parsed.kind in PERSISTABLE_KINDS and parsed.rest:
        return parsed.without_init().wire()
    return None


def _sandbox_context() -> tuple[str | None, str | None, bool]:
    # Lazy (boundary): the LibreOffice process imports this module for its constants
    # (plugin/calc/duckdb_tools.py), and venv_sandbox would load the smolagents executor and patch
    # its thread pool there. Outside run_sandboxed_code the three getters return None, None, False.
    from plugin.scripting.venv.venv_sandbox import (
        current_sandbox_scoped_dir,
        current_sandbox_session_id,
        sandbox_execute_active,
    )
    return current_sandbox_session_id(), current_sandbox_scoped_dir(), sandbox_execute_active()


def _jail_folder(folder: str | None) -> str | None:
    """Inside ``run_sandboxed_code`` the folder is the one the host bound for this execute (``None`` for an unsaved document).

    A folder the cell passes is ignored, so a cell cannot read files from, or jail the workbook catalog to, a directory it chose. Host callers keep their folder.
    """
    _sid, bound, cell_active = _sandbox_context()
    return bound if cell_active else folder


def resolve_duckdb_session_id(session_id: str | None = None) -> str | None:
    """Explicit id, else the current shared-kernel sandbox session (if persistable).

    Host callers (trusted SQL, tests) may name a workbook. A sandboxed cell
    that passes an explicit session id must not open another workbook's
    catalog.
    """
    live_sid, _scoped, cell_active = _sandbox_context()
    current = persistable_duckdb_session_id(live_sid)
    if session_id is None:
        return current
    requested = persistable_duckdb_session_id(session_id)
    # A foreign session id, or one that would skip the workbook catalog, is
    # ignored inside run_sandboxed_code. The cell session is used.
    if cell_active and requested != current:
        return current
    return requested


def _close_connection(con: Any) -> None:
    try:
        con.close()
    except Exception:
        log.debug("DuckDB session close failed", exc_info=True)


def _connection_alive(con: Any) -> bool:
    try:
        con.execute("SELECT 1")
        return True
    except Exception:
        return False


def close_session_duckdb(session_id: str) -> None:
    """Host only: close the cached DuckDB connection for *session_id*.

    The caller has already chosen the session (Reset Python Session, init
    change, LRU eviction, or ``reset_session_duckdb`` after resolving).
    Registered tables must not outlive the Python namespace they were built in,
    so every kernel drop closes the catalog too. Not exported to scripts.
    """
    keys = {session_id}
    normalized = persistable_duckdb_session_id(session_id)
    if normalized:
        keys.add(normalized)
    with _SESSION_LOCK:
        cons = [_SESSION_CONNECTIONS.pop(key, None) for key in keys]
    for con in cons:
        if con is not None:
            _close_connection(con)


def reset_session_duckdb(session_id: str) -> None:
    """Script-facing (``writeragent.scripting.duckdb_sql``).

    Closes only the calling cell's own workbook catalog: inside
    ``run_sandboxed_code``, an id that names another workbook resolves to the
    cell's own session (``resolve_duckdb_session_id``), and an isolated cell
    closes nothing. Outside the sandbox the named id is closed.
    """
    key = resolve_duckdb_session_id(session_id)
    if key is not None:
        close_session_duckdb(key)


def session_duckdb(session_id: str | None = None) -> Any:
    """Return a DuckDB in-memory connection for ``=PY()`` / tools.

    Shared kernel (persistable ``session_id`` or current sandbox session): the
    same guarded connection and registered tables until Reset Python Session or
    ``invalidate_session_tables()``. Isolated / chat (no persistable session):
    a fresh connection each call. ``execute`` / ``sql`` use the read-only
    firewall; raw ``import duckdb`` still bypasses that wrap.
    """
    con, _persist = _acquire_duckdb(session_id)
    return con


def _quote_duckdb_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _main_catalog_entries(raw: Any, name: str) -> list[tuple[str, str]]:
    # DuckDB resolves identifiers case-insensitively, so the lookup must too.
    sql = (
        "SELECT table_catalog, table_type FROM information_schema.tables "
        "WHERE table_schema = 'main' AND lower(table_name) = lower(?)"
    )
    rows = raw.execute(sql, [name]).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def _memory_view_definition(raw: Any, name: str) -> str | None:
    sql = (
        "SELECT view_definition FROM information_schema.views "
        "WHERE table_catalog = 'memory' AND table_schema = 'main' AND table_name = ?"
    )
    try:
        rows = raw.execute(sql, [name]).fetchall()
    except _require_duckdb().Error:
        return None
    if not rows:
        return None
    val = rows[0][0]
    return str(val) if val is not None else None


def _unregister(raw: Any, name: str) -> None:
    # unregister raises when the name was never register()'d.
    # Swallow so a missing relation does not skip the catalog DROP or the stem drop.
    try:
        raw.unregister(name)
    except Exception as exc:
        log.debug("Failed to unregister %r: %s", name, exc)


def _drop_catalog_name(raw: Any, name: str) -> None:
    try:
        entries = _main_catalog_entries(raw, name)
    except Exception as exc:
        log.warning("Failed to query catalog for %r: %s", name, exc)
        _unregister(raw, name)
        return

    quoted = _quote_duckdb_ident(name)
    has_base_table = False
    for _cat, table_type in entries:
        if table_type == "VIEW":
            raw.execute(f"DROP VIEW IF EXISTS {quoted}")
        elif table_type == "BASE TABLE":
            has_base_table = True

    if has_base_table:
        raw.execute(f"DROP TABLE IF EXISTS {quoted}")

    _unregister(raw, name)


def invalidate_session_tables(
    names: list[str] | tuple[str, ...] | None = None,
    *,
    session_id: str | None = None,
) -> None:
    """Drop registered relations, views, or tables, or close the session catalog when *names* is omitted.

    Drops a register() relation, a CREATE VIEW, or a CREATE TABLE. A flat-file
    stem view that selects from the dropped table is dropped with it.
    Use this when a cell must discard a snapshot without Reset Python Session.
    """
    key = resolve_duckdb_session_id(session_id)
    if key is None:
        return
    if not names:
        close_session_duckdb(key)
        return
    with _SESSION_LOCK:
        con = _SESSION_CONNECTIONS.get(key)
    if con is None:
        return
    raw = _raw_duckdb(con)
    for item in names:
        name = str(item).strip()
        if not name:
            continue
        try:
            # Drop via information_schema because unregister() is a no-op for CREATE TABLE/VIEW materialized snapshots.
            # Also drop stem views that select from the dropped table.
            stem = os.path.splitext(name)[0]
            stem_def: str | None = None
            if stem and stem != name:
                stem_def = _memory_view_definition(raw, stem)

            _drop_catalog_name(raw, name)

            if stem_def is not None and _quote_duckdb_ident(name) in stem_def:
                _drop_catalog_name(raw, stem)
        except Exception:
            log.debug("invalidate_session_tables: could not drop %s", name, exc_info=True)


def _acquire_duckdb(session_id: str | None) -> tuple[Any, bool]:
    """Return ``(connection, persist)``. Persist means do not close after the query.

    Cached connections are ``GuardedDuckDBConnection`` wrappers so
    ``session_duckdb() is session_duckdb()`` stays true for a persistable id
    and ``execute`` / ``sql`` still hit the firewall.
    """
    duckdb = _require_duckdb()

    key = resolve_duckdb_session_id(session_id)
    if key is None:
        # Isolated / writeragent:sql trusted action: per-request catalog.
        return GuardedDuckDBConnection(duckdb.connect(), persist=False), False
    with _SESSION_LOCK:
        con = _SESSION_CONNECTIONS.get(key)
        if con is not None and _connection_alive(con):
            return con, True
        if con is not None:
            _close_connection(con)
        con = GuardedDuckDBConnection(duckdb.connect(), persist=True)
        _SESSION_CONNECTIONS[key] = con
        return con, True


def _register_relation(con: Any, name: str, rel: Any) -> None:
    """Replace a prior registration so a recalc snapshot overwrites a stale table."""
    raw = _raw_duckdb(con)
    _unregister(raw, name)
    raw.register(name, rel)


# Disk/network side effects only. In-memory CREATE VIEW / TABLE / INSERT stay
# allowed so shared-kernel ``session_duckdb()`` register workflows work.
# Match only at a statement boundary ((?:^|;)\s*). A bare identifier
# anywhere would flag 'SELECT load, copy FROM t'. SET, PRAGMA, CALL,
# CREATE SECRET, and DETACH are statements too.
# FORCE INSTALL does not start with INSTALL and needs its own alternative,
# or a cell could install httpfs. UPDATE EXTENSIONS fetches extension
# updates; a table UPDATE does not say EXTENSIONS. RESET would undo
# settings on a connection that is not lock_configuration'd, the same
# hole as SET.
_BLOCKED_STMT_RE = re.compile(
    r"""(?isx)
    (?:^|;)\s*(?:\(\s*)*
    (?:
        COPY\b
        | EXPORT\b
        | ATTACH\b
        | DETACH\b
        | INSTALL\b
        | FORCE\s+INSTALL\b
        | LOAD\b
        | SET\b
        | RESET\b
        | PRAGMA\b
        | CALL\b
        | UPDATE\s+EXTENSIONS\b
        | CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMPORARY|PERSISTENT)\s+)?SECRET\b
    )
    """
)

_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_URI_RE = re.compile(r"(?i)^(?:https?|s3|file|ftp)://")

# Division is not a path. 'price /100' must not match. Unquoted '/' is
# left out; '..', '~/', a drive letter, and a URI are escapes.
_REMAINDER_PATH_RE = re.compile(
    r"""(?ix)
    (?:
        \.\.[/\\]
        | ~/
        | [A-Za-z]:[/\\]
        | (?:https?|s3|file|ftp)://
    )
    """
)

# One left-to-right pass for strings, dollar quotes ($tag$...$tag$), and
# comments, so '--' or '/*' inside a string cannot swallow the rest
# ("SELECT '--'; COPY t TO 'x'"). E'…' strings take backslash escapes
# (E'\x2F' is /), so their text cannot be checked for paths and they are
# refused. DuckDB lexes 1E'…' as an E-string while x_E'…' is an identifier
# followed by an ordinary string. '$' stays in the lookbehind: DuckDB 1.5.6
# rejects SELECT $$a$$E'x' as a syntax error at the E-string (two literals
# in a row), and foo$E'x' is a typed literal, not an E-string. Non-ASCII
# letters before E are over-refused (DuckDB continues an identifier through
# bytes \200-\377, so résuméE'x' is a type name).
_TOKEN_RE = re.compile(
    r"""(?isx)
    (?P<line_comment> --[^\n]* )
    | (?P<block_comment> /\* .*? \*/ )
    | (?P<escape_quote> (?<![A-Za-z_$]) E ' (?: \\. | '' | [^'\\] )* ' )
    | (?P<single_quote> ' (?: '' | [^'] )* ' )
    | (?P<double_quote> " (?: "" | [^"] )* " )
    | (?P<dollar_quote> \$ (?P<tag> [A-Za-z0-9_]* ) \$ .*? \$ (?P=tag) \$ )
    """
)


# __getattr__ forwards only these. Forwarding every connection method, or
# a public raw-connection attribute (the class keeps it name-mangled as
# ``__con``), would let read_csv or ``con._con.execute`` skip the
# read-only firewall.
_GUARDED_FORWARDED = frozenset({"register", "unregister", "df"})


class GuardedDuckDBConnection:
    """Delegate to an in-memory DuckDB connection; ``execute`` / ``sql`` use the firewall.

    Register / CREATE VIEW stay available. Raw ``import duckdb`` is allowed and
    unguarded; ``session_duckdb()`` returns this wrapper as an advisory guard.
    """

    def __init__(self, con: Any, *, persist: bool) -> None:
        self.__con = con
        self.__persist = persist
        self.__confined = False
        self.__jailed_folder: str | None = None

    def _raw_connection(self) -> Any:
        return self.__con

    def confine_persist_folder(self, folder: str | None) -> None:
        if not self.__persist or self.__confined:
            return
        chosen = _jail_folder(folder)
        if not chosen:
            return
        if _duckdb_version_tuple() < (1, 3):
            return
        base = os.path.realpath(chosen)
        if self.__jailed_folder is not None and self.__jailed_folder != base:
            log.warning("Cannot widen jailed DuckDB folder from %r to %r", self.__jailed_folder, base)
            return
        # Setting allowed_directories alone does not restrict reads; it is only an
        # allowlist after external access is off, and DuckDB then refuses to change
        # it. Absolute paths under base still read. Relative paths are not a hit
        # for _string_looks_like_escape (read_csv('etc/passwd') is allowed by the
        # regex); enable_external_access=false rejects them.
        # That is why flat files are registered with resolve_flat_file_path's absolute
        # path and why this runs once.
        escaped_base = base.replace("'", "''")
        self.__con.execute(f"SET allowed_directories=['{escaped_base}']")
        self.__con.execute("SET enable_external_access=false")
        self.__jailed_folder = base
        self.__confined = True

    def _confine_ephemeral(self) -> None:
        if self.__persist or self.__confined:
            return
        self.__con.execute("SET enable_external_access=false")
        self.__con.execute("SET lock_configuration=true")
        self.__confined = True

    def _prepare(self, sql: str) -> None:
        _raise_if_write_or_escape(sql)
        if self.__persist:
            self.confine_persist_folder(None)
        else:
            self._confine_ephemeral()

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self._prepare(sql)
        return self.__con.execute(sql, *args, **kwargs)

    def sql(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        self._prepare(sql)
        return self.__con.sql(sql, *args, **kwargs)

    def close(self) -> None:
        self.__con.close()

    def __getattr__(self, name: str) -> Any:
        if name not in _GUARDED_FORWARDED:
            raise AttributeError(f"{type(self).__name__!r} has no attribute {name!r}")
        return getattr(self.__con, name)


def _raw_duckdb(con: GuardedDuckDBConnection) -> Any:
    """The connection inside a guard. Module code only — not ``session_duckdb()._con``."""
    return con._raw_connection()


def _strip_sql_comments_and_strings(sql: str) -> tuple[str, list[str], bool]:
    """Return (sql without comments/strings, inner string literals, whether an E-string appeared).

    Statements are judged on the remainder; path escapes live in the ordinary
    strings. Single-pass tokenization prevents string contents from being
    misinterpreted as comments or vice-versa. An E-string is not returned as a
    literal: its backslash escapes are not decoded, and the caller refuses the
    statement.
    """
    strings: list[str] = []
    chunks: list[str] = []
    has_escape_string = False
    pos = 0
    for m in _TOKEN_RE.finditer(sql):
        chunks.append(sql[pos : m.start()])
        pos = m.end()
        if m.group("escape_quote"):
            has_escape_string = True
            chunks.append(" ")
        elif m.group("single_quote"):
            raw = m.group("single_quote")
            strings.append(raw[1:-1].replace("''", "'"))
            chunks.append(" ")
        elif m.group("double_quote"):
            raw = m.group("double_quote")
            strings.append(raw[1:-1].replace('""', '"'))
            chunks.append(" ")
        elif m.group("dollar_quote"):
            tag = m.group("tag")
            prefix_len = len(tag) + 2
            strings.append(m.group("dollar_quote")[prefix_len:-prefix_len])
            chunks.append(" ")
        else:
            # line or block comment replaced by space
            chunks.append(" ")
    chunks.append(sql[pos:])
    remainder = "".join(chunks)
    return remainder, strings, has_escape_string


# Every literal is checked, including double quotes, because DuckDB accepts
# read_csv("/etc/passwd") outside FROM. Limiting the check to FROM / JOIN would
# miss that. A relative path with a slash is not a regex hit; the external-access
# jail covers it once a folder is known.
# A lone '/' or '\' is a delimiter, not an escape. startswith("/") would
# reject split_part(x, '/', 1) and replace(p, '/', '_').
def _string_looks_like_escape(literal: str) -> bool:
    text = literal.strip()
    if not text or text in ("/", "\\"):
        return False
    if text.startswith(("/", "\\", "~/")) or text.startswith("~\\"):
        return True
    if ".." in text and ("/" in text or "\\" in text):
        return True
    if _DRIVE_RE.match(text) or _URI_RE.match(text):
        return True
    return False


def _file_spec_looks_like_escape(spec: str) -> bool:
    """True when a files= entry is not a scoped basename (``../``, slashes, ``~``)."""
    text = str(spec).strip()
    if not text:
        return False
    base = os.path.basename(text)
    return base != text or base in (".", "..") or ".." in text


def _looks_like_write_or_escape(sql: str) -> bool:
    remainder, strings, has_escape_string = _strip_sql_comments_and_strings(str(sql))
    if has_escape_string:
        return True
    if _BLOCKED_STMT_RE.search(remainder):
        return True
    if _REMAINDER_PATH_RE.search(remainder):
        return True
    return any(_string_looks_like_escape(item) for item in strings)


def _raise_if_write_or_escape(sql: str) -> None:
    if _looks_like_write_or_escape(sql):
        raise SqlError("READONLY_VIOLATION", _READONLY_VIOLATION_MESSAGE)


def _truncation_warning(total: int) -> str:
    return (
        f"Result truncated: showing {MAX_TABLE_ROWS} of {total} rows "
        f"(MAX_TABLE_ROWS={MAX_TABLE_ROWS}). This is not the full result — "
        f"add LIMIT or aggregate to see the complete set."
    )


def _ok_sql_result(
    helper: str,
    df: Any,
    *,
    files_used: list[str] | None = None,
) -> dict[str, Any]:
    """Shape a SQL DataFrame like analysis helpers: tables + flags + metrics."""
    table = table_from_df(df, name="sql_result", max_rows=MAX_TABLE_ROWS)
    # table_from_df already sets truncated / total_rows; keep columns/rows at
    # top level so existing chat/tool callers keep working.
    total = table["total_rows"]
    truncated = table["truncated"]
    rows = table["rows"]
    warning = _truncation_warning(total) if truncated else None
    flags = [warning] if warning else []
    payload: dict[str, Any] = {
        "columns": table["columns"],
        "rows": rows,
        "truncated": truncated,
        "total_rows": total,
        "row_cap": MAX_TABLE_ROWS,
        "files_used": files_used or [],
        "tables": [table],
        "flags": flags,
        "metrics": {
            "returned_rows": len(rows),
            "total_rows": total,
            "row_cap": MAX_TABLE_ROWS,
            "truncated": truncated,
        },
    }
    if warning:
        payload["warning"] = warning
        # ``message`` is a priority key in generic RPS HTML insert — bold, not a footnote.
        payload["message"] = warning
    return ok_result(helper, **payload)


def _validate_files(scoped_dir: str, files: list[str] | None) -> list[str]:
    """Return validated absolute paths for the given specs. Fail loud on gaps."""
    validated: list[str] = []
    for raw in files or []:
        spec = str(raw).strip()
        if not spec:
            continue
        validated.append(resolve_flat_file_path(scoped_dir, spec))
    return validated


def _register_preloaded(con: Any, preloaded: dict[str, Any] | None) -> None:
    if not preloaded:
        return

    registered_stems: set[str] = set()
    for orig_name, data in preloaded.items():
        # CalcRange refuses ``bool()`` (ambiguous truth value). Empty list/dict
        # is still a skip; a live =PY() range must register.
        if not orig_name or data is None:
            continue
        if isinstance(data, (list, tuple, dict)) and not data:
            continue
        try:
            if isinstance(data, dict) and "grid" in data:
                g = data["grid"]
                h = bool(data.get("headers", True))
                coerced = resolve_df(g, headers=h, sheet_hint=orig_name)
            else:
                coerced = resolve_df(data, headers=True, sheet_hint=orig_name)
            _register_relation(con, orig_name, coerced.df)
            stem = os.path.splitext(orig_name)[0]
            if stem and stem != orig_name:
                # This check is this batch only. A stem already in the catalog
                # is refreshed by _register_relation when the same name is
                # preloaded again. Do not treat a live catalog hit as a
                # collision here.
                if stem in preloaded or stem in registered_stems:
                    log.warning(
                        "Skipping stem alias %r for %r: name collision",
                        stem,
                        orig_name,
                    )
                else:
                    try:
                        _register_relation(con, stem, coerced.df)
                        registered_stems.add(stem)
                    except Exception as alias_err:
                        log.warning(
                            "Failed to register stem alias %r for %r: %s",
                            stem,
                            orig_name,
                            alias_err,
                        )
        except Exception as reg_err:
            log.warning("Failed to register preloaded table %s: %s", orig_name, reg_err)
            raise


def _register_flat_files(
    con: Any,
    flat_files: dict[str, str],
    scoped_dir: str,
) -> list[str]:
    raw = _raw_duckdb(con)
    created_stems: set[str] = set()
    bound_stems: list[str] = []
    for name, path in flat_files.items():
        if not name or not path:
            continue
        p = resolve_flat_file_path(scoped_dir, str(path))
        try:
            rel = _read_flat_relation(raw, p)
        except Exception as flat_err:
            raise SqlError(
                "FLAT_FILE_READ_ERROR",
                f"Could not read {os.path.basename(p)!r} as table {name!r}: {flat_err}",
            ) from flat_err

        # The flat file is copied into memory before external access is turned
        # off, or a later query on it fails. That copy is made before the old
        # name is dropped, so a file that fails to convert leaves the existing
        # relation in place.
        quoted_name = _quote_duckdb_ident(name)
        raw.register("_wa_tmp_import", rel)
        try:
            raw.execute('CREATE TABLE "_wa_tmp_table" AS SELECT * FROM _wa_tmp_import')
            _drop_catalog_name(raw, name)
            raw.execute(f'ALTER TABLE "_wa_tmp_table" RENAME TO {quoted_name}')
        finally:
            raw.execute('DROP TABLE IF EXISTS "_wa_tmp_table"')
            _unregister(raw, "_wa_tmp_import")

        stem = os.path.splitext(name)[0]
        if not stem or stem == name:
            continue

        if stem in flat_files:
            if os.path.basename(str(flat_files[stem])) == os.path.basename(str(path)):
                continue
            log.warning("Skipping stem alias %r for %r: name collision", stem, name)
            continue

        if stem in created_stems:
            log.warning("Skipping stem alias %r for %r: name collision", stem, name)
            continue

        existing_entries = _main_catalog_entries(raw, stem)
        if existing_entries:
            existing_def = _memory_view_definition(raw, stem)
            if existing_def is not None and quoted_name in existing_def:
                bound_stems.append(stem)
                continue
            log.warning("Skipping stem alias %r for %r: name collision", stem, name)
            continue

        quoted_stem = _quote_duckdb_ident(stem)
        try:
            raw.execute(f"CREATE VIEW {quoted_stem} AS SELECT * FROM {quoted_name}")
            created_stems.add(stem)
            bound_stems.append(stem)
        except Exception as alias_err:
            log.warning("Failed to create view for stem %r: %s", stem, alias_err)

    return bound_stems


# Shared by query_folder_sql and query_folder_df. query_folder_df needs the
# full frame, not a MAX_TABLE_ROWS slice, and the original SqlError code.
def _execute(
    scoped_dir: str | None,
    sql: str,
    files: list[str] | dict[str, str] | None = None,
    preloaded: dict[str, Any] | None = None,
    flat_files: dict[str, str] | None = None,
    *,
    session_id: str | None = None,
    helper: str = "query_folder_sql",
) -> tuple[Any, list[str]]:
    """Execute SQL against preloaded tables and scoped folder files, returning (df, used_files)."""
    _require_duckdb(helper)
    scoped_dir = _jail_folder(scoped_dir)

    if not sql or not str(sql).strip():
        raise SqlError("INVALID_SQL", "sql is required")

    _raise_if_write_or_escape(str(sql))

    # Normalize once: str -> [str], tuple -> list. A bare string would be
    # walked character by character, and a tuple would skip the escape check.
    normalized_files: list[str] | dict[str, str] | None = None
    if isinstance(files, str):
        normalized_files = [files]
    elif isinstance(files, tuple):
        normalized_files = list(files)
    else:
        normalized_files = files

    file_specs: list[str] = []
    if isinstance(normalized_files, list):
        file_specs = [str(x) for x in normalized_files]
    elif isinstance(normalized_files, dict):
        file_specs = [str(v) for v in normalized_files.values()]

    if any(_file_spec_looks_like_escape(spec) for spec in file_specs):
        raise SqlError("READONLY_VIOLATION", _READONLY_VIOLATION_MESSAGE)

    if not scoped_dir and (normalized_files or flat_files):
        raise SqlError(
            "MISSING_SCOPED_DIR",
            "scoped_dir is required for file-based queries (resolved on host)",
        )

    base = os.path.realpath(scoped_dir) if scoped_dir else None

    validated: list[str] = []
    resolved_flat = dict(flat_files) if flat_files else {}

    # The check above guarantees files are empty when scoped_dir is; the
    # scoped_dir tests below only narrow its type.
    if isinstance(normalized_files, list) and scoped_dir:
        validated = _validate_files(scoped_dir, normalized_files)
        for p in validated:
            bn = os.path.basename(p)
            if bn not in resolved_flat:
                resolved_flat[bn] = p
    elif isinstance(normalized_files, dict) and scoped_dir:
        for k, v in normalized_files.items():
            if k and str(v).strip():
                resolved_flat[k] = resolve_flat_file_path(scoped_dir, v)

    stem_aliases: list[str] = []
    con, persist = _acquire_duckdb(session_id)
    try:
        if persist:
            con.confine_persist_folder(base)
        _register_preloaded(con, preloaded)
        if resolved_flat and base:
            stem_aliases = _register_flat_files(con, resolved_flat, scoped_dir=base)

        # The worker never chdirs (another cell on this process would see the
        # new cwd). FROM 'name.csv' reads the table registered under that
        # name, so it works with external access off.
        df = con.execute(sql).df()
    except SqlError:
        raise
    except Exception as exc:
        # A DuckDB error is a failed query. Anything else keeps the traceback.
        if _is_duckdb_error(exc):
            log.warning("SQL execution failed: %s", exc)
        else:
            log.exception("SQL execution failed unexpectedly")
        raise SqlError("DUCKDB_ERROR", str(exc)) from exc
    finally:
        if not persist:
            _close_connection(con)

    used: list[str] = []
    if preloaded:
        used.extend(preloaded.keys())
    used.extend(os.path.basename(p) for p in validated)
    if resolved_flat:
        used.extend(resolved_flat.keys())
    used.extend(stem_aliases)
    return df, list(dict.fromkeys(used))


def _handle_sql_error(exc: Exception, helper: str) -> dict[str, Any]:
    if isinstance(exc, SqlError):
        return error_result(exc.code, str(exc), helper=helper)
    # A DuckDB error is a failed query. Anything else keeps the traceback.
    if _is_duckdb_error(exc):
        log.warning("%s failed: %s", helper, exc)
    else:
        log.exception("%s failed", helper)
    return error_result("DUCKDB_ERROR", str(exc), helper=helper)


def query_folder_df(
    sql: str,
    files: list[str] | dict[str, str] | None = None,
    scoped_dir: str | None = None,
    *,
    preloaded: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> Any:
    """Run read-only SQL against folder files or preloaded tables, returning a DataFrame.

    Raises SqlError on failure. Inside a sandboxed cell, ``scoped_dir`` is ignored and the document folder the host bound is used.
    """
    helper = "query_folder_df"
    df, _used = _execute(
        scoped_dir,
        sql,
        files=files,
        preloaded=preloaded,
        session_id=session_id,
        helper=helper,
    )
    return df


def run_sql(
    sql: str,
    con: Any | None = None,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Guarded SQL for ``=PY()``: a result dict capped at ``MAX_TABLE_ROWS`` rows with ``truncated`` / ``warning`` set when cut; a SqlError becomes an error dict."""
    helper = "run_sql"
    _require_duckdb(helper)

    if not sql or not str(sql).strip():
        return error_result("INVALID_SQL", "sql is required", helper=helper)

    persist = False
    acquired: Any = None
    try:
        if con is None:
            acquired, persist = _acquire_duckdb(session_id)
            target_con = acquired
        else:
            target_con = con

        # GuardedDuckDBConnection.execute already scans for writes. Scan here
        # only when the connection is not guarded.
        if not isinstance(target_con, GuardedDuckDBConnection):
            _raise_if_write_or_escape(sql)
        df = target_con.execute(sql).df()
        return _ok_sql_result(helper, df)
    except Exception as exc:
        return _handle_sql_error(exc, helper)
    finally:
        if acquired is not None and not persist:
            _close_connection(acquired)


def query_folder_sql(
    scoped_dir: str | None,
    sql: str,
    files: list[str] | dict[str, str] | None = None,
    preloaded: dict[str, Any] | None = None,
    flat_files: dict[str, str] | None = None,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Run read-only SQL against scoped folder files + preloaded tables (from sibling spreadsheets or live ranges).

    Inside a sandboxed cell, ``scoped_dir`` is ignored and the document folder the host bound is used.

    - preloaded: dict table_name -> 2D grid data (from host LO reads for ranges/office files).
      ``'data'`` is conventional for sheet ranges.
    - files: list or dict of basenames. Each basename is copied into an
      in-memory table, and its stem (``sales`` for ``sales.csv``) becomes a
      view of it unless that name is already taken (logged and skipped, see
      _register_flat_files). The worker does not chdir.
    - flat_files: dict name -> full validated path for direct DuckDB reads.
    - session_id: shared-kernel workbook id. When persistable (or the current
      ``=PY()`` sandbox session is), reuse one connection and keep tables
      that this call does not re-register. Isolated / omitted: per-request.

    Results longer than ``MAX_TABLE_ROWS`` set ``truncated=True`` and a visible
    ``warning`` / ``flags`` / ``message`` — do not treat ``rows`` as complete.
    """
    helper = "query_folder_sql"
    try:
        df, used = _execute(
            scoped_dir,
            sql,
            files=files,
            preloaded=preloaded,
            flat_files=flat_files,
            session_id=session_id,
            helper=helper,
        )
        return _ok_sql_result(helper, df, files_used=used)
    except Exception as exc:
        return _handle_sql_error(exc, helper)
