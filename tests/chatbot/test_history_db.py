"""Unit tests for JSON chat history (no LibreOffice)."""

from __future__ import annotations

import json
import os
from contextlib import closing

import pytest

from plugin.chatbot.history_db import JSONHistory


def test_json_history_roundtrip_and_no_temp_leftovers(tmp_path):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))
    history.add_message("user", "Hello JSON!")
    history.add_message("assistant", "Thinking...")
    assert history.get_messages() == [
        {"role": "user", "content": "Hello JSON!"},
        {"role": "assistant", "content": "Thinking..."},
    ]
    leftovers = [name for name in os.listdir(history.history_dir) if name.startswith(".history-")]
    assert leftovers == []


def test_json_history_refuses_to_replace_unreadable_file(tmp_path):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))
    history.add_message("user", "keep")
    with open(history.file_path, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    corrupt = open(history.file_path, encoding="utf-8").read()

    with pytest.raises(json.JSONDecodeError):
        history.get_messages()
    history.add_message("user", "new")

    assert open(history.file_path, encoding="utf-8").read() == corrupt


def test_json_history_reraises_oserror(tmp_path, monkeypatch):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))
    history.add_message("user", "keep")

    real_open = open

    def _boom(*args, **kwargs):
        if args and args[0] == history.file_path and args[1:][:1] == ("r",):
            raise OSError("disk")
        return real_open(*args, **kwargs)

    monkeypatch.setattr("builtins.open", _boom)
    with pytest.raises(OSError):
        history.get_messages()


def test_json_history_rejects_non_list(tmp_path):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))
    with open(history.file_path, "w", encoding="utf-8") as handle:
        handle.write("{}")
    with pytest.raises(json.JSONDecodeError):
        history.get_messages()
    history.add_message("user", "new")
    assert open(history.file_path, encoding="utf-8").read() == "{}"


def test_message_to_dict_plain_row_and_media_markers():
    from plugin.chatbot.history_db import AUDIO_ATTACHED_PLACEHOLDER, message_to_dict

    text = message_to_dict("user", "hello")
    assert text == {"role": "user", "content": "hello"}
    marked = message_to_dict("user", [
        {"type": "text", "text": "see"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "input_audio"},
    ])
    assert marked["content"] == f"see {AUDIO_ATTACHED_PLACEHOLDER} [Image Attached]"
    assert "AAAA" not in marked["content"]


def test_get_chat_history_falls_back_to_json_when_sqlite_unavailable(tmp_path, monkeypatch):
    import plugin.chatbot.history_db as hdb

    monkeypatch.setattr(hdb, "HAS_SQLITE", False)
    store = hdb.get_chat_history("s1", db_path=str(tmp_path / "hist.db"))
    assert isinstance(store, hdb.JSONHistory)


def test_message_to_dict_null_or_non_str_text_part():
    """A present text key of None used to TypeError inside " ".join before add_message's try."""
    from plugin.chatbot.history_db import message_to_dict

    row = message_to_dict("user", [
        {"type": "text", "text": None},
        {"type": "text", "text": "keep"},
        {"type": "text"},
        {"type": "text", "text": 12},
    ])
    assert row["content"] == "keep\n12"


def test_json_history_hashes_session_ids(tmp_path):
    import hashlib
    from plugin.chatbot.history_db import _json_history_filename

    db_path = str(tmp_path / "writeragent_history.db")
    history_dir = db_path + ".d"
    os.makedirs(history_dir, exist_ok=True)

    # 1. Unsafe ids are hashed.
    history = JSONHistory("../outside", db_path)
    assert os.path.dirname(history.file_path) == history.history_dir
    assert os.path.basename(history.file_path) == _json_history_filename("../outside", history.history_dir)
    assert "/" not in os.path.basename(history.file_path)
    assert os.path.basename(history.file_path) != "../outside.json"

    # 2. Safe plain lowercase ids are NOT hashed.
    plain = JSONHistory("session_abc", db_path)
    assert plain.file_path.endswith("session_abc.json")

    # 3. Case variants do not share a file (one hashes, one does not).
    plain_A = JSONHistory("session_A", db_path)
    plain_a = JSONHistory("session_a", db_path)
    assert plain_A.file_path != plain_a.file_path
    assert plain_a.file_path.endswith("session_a.json")
    expected_hash_A = hashlib.sha256(b"session_A").hexdigest()
    assert plain_A.file_path.endswith(f"{expected_hash_A}.json")

    # 4. If an old safe uppercase file exists, we fall back to it.
    open(os.path.join(history_dir, "session_B.json"), "w").close()
    plain_B = JSONHistory("session_B", db_path)
    assert plain_B.file_path.endswith("session_B.json")

    # 5. On a case-insensitive FS, the check must be exact.
    # We simulate this by checking that if only 'session_c.json' is present,
    # requesting 'session_C' produces a hashed filename (it should not wrongly
    # fall back to 'session_C.json' just because a case-insensitive exists() returns True).
    open(os.path.join(history_dir, "session_c.json"), "w").close()
    plain_C = JSONHistory("session_C", db_path)
    expected_hash_C = hashlib.sha256(b"session_C").hexdigest()
    assert plain_C.file_path.endswith(f"{expected_hash_C}.json")


def test_json_history_refuses_to_replace_invalid_utf8_file(tmp_path):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))
    history.add_message("user", "keep")
    with open(history.file_path, "wb") as handle:
        handle.write(b"\xff\xff")
    corrupt = open(history.file_path, "rb").read()

    with pytest.raises(UnicodeDecodeError):
        history.get_messages()
    history.add_message("user", "new")

    assert open(history.file_path, "rb").read() == corrupt


def test_json_history_reraises_save_oserror(tmp_path, monkeypatch):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))

    def _boom(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr("plugin.framework.config.os.replace", _boom)
    with pytest.raises(OSError):
        history.add_message("user", "new")


def test_existing_sqlite_db_does_not_fall_back_to_json(tmp_path, monkeypatch):
    import sqlite3

    from plugin.chatbot import history_db

    db_path = tmp_path / "writeragent_history.db"
    db_path.write_text("not a database", encoding="utf-8")

    def _boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(history_db.sqlite3, "connect", _boom)
    with pytest.raises(sqlite3.OperationalError):
        history_db.get_chat_history("sid", str(db_path))
    assert not (tmp_path / "writeragent_history.db.d").exists()


def test_json_history_saves_null_text_part(tmp_path):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))
    history.add_message("user", [{"type": "text", "text": None}, {"type": "text", "text": "keep"}])
    assert history.get_messages()[0]["content"] == "keep"


def test_sqlite_closes_connection_and_saves_null_text(tmp_path, monkeypatch):
    import sqlite3

    from plugin.chatbot import history_db

    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def _wrap(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(history_db.sqlite3, "connect", _wrap)
    db_path = str(tmp_path / "history.db")
    history = history_db.SQLite3History("sid", db_path)
    history.add_message("user", [{"type": "text", "text": None}])
    assert history.get_messages()[0]["content"] == ""
    history.replace_messages([])
    # init, add, get, replace (per-call) + 1 process-lifetime keeper connection.
    assert len(opened) == 5
    keeper = opened[1]
    per_call = [opened[0], opened[2], opened[3], opened[4]]
    for conn in per_call:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    # Keeper remains open until explicitly reset.
    keeper.execute("SELECT 1")
    history_db.reset_history_keepers_for_tests()
    with pytest.raises(sqlite3.ProgrammingError):
        keeper.execute("SELECT 1")


def test_sqlite_connect_sets_wal_and_synchronous_normal(tmp_path):
    import sqlite3

    from plugin.chatbot.history_db import SQLite3History

    db_path = str(tmp_path / "history.db")
    history = SQLite3History("sid", db_path)
    history.add_message("user", "hi")

    with history._connect() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert journal_mode.lower() == "wal"
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
        assert synchronous == 1

    with closing(sqlite3.connect(db_path)) as raw_conn:
        raw_synchronous = raw_conn.execute("PRAGMA synchronous").fetchone()[0]
        assert raw_synchronous == 2

    assert history.get_messages() == [{"role": "user", "content": "hi"}]


def test_sqlite_wal_persists_across_commits(tmp_path):
    from plugin.chatbot import history_db

    db_path = str(tmp_path / "history.db")
    history = history_db.SQLite3History("sid", db_path)
    history.add_message("user", "hi")

    wal_path = db_path + "-wal"
    assert os.path.exists(wal_path)
    assert os.path.getsize(wal_path) > 0
    assert history.get_messages() == [{"role": "user", "content": "hi"}]
    assert os.path.exists(wal_path)
    assert os.path.getsize(wal_path) > 0

    history_db.reset_history_keepers_for_tests()
    assert not os.path.exists(wal_path)


def test_sqlite_connect_closes_connection_on_pragma_failure(tmp_path, monkeypatch):
    import sqlite3

    from plugin.chatbot import history_db

    db_path = str(tmp_path / "history.db")
    history = history_db.SQLite3History("sid", db_path)

    real_connect = sqlite3.connect
    captured_conn: sqlite3.Connection | None = None

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if "PRAGMA synchronous" in sql:
                raise sqlite3.OperationalError("forced pragma failure")
            return super().execute(sql, *args, **kwargs)

    def _failing_connect(*args, **kwargs):
        nonlocal captured_conn
        kwargs["factory"] = FailingConnection
        conn = real_connect(*args, **kwargs)
        captured_conn = conn
        return conn

    monkeypatch.setattr(history_db.sqlite3, "connect", _failing_connect)

    with pytest.raises(sqlite3.OperationalError, match="forced pragma failure"):
        history.add_message("user", "x")

    assert captured_conn is not None
    with pytest.raises(sqlite3.ProgrammingError):
        captured_conn.execute("SELECT 1")


def test_sqlite_skips_undecodable_row(tmp_path):
    from plugin.chatbot.history_db import SQLite3History
    import sqlite3

    db_path = str(tmp_path / "history.db")
    history = SQLite3History("sid", db_path)
    history.add_message("user", "keep")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO message_store (session_id, message) VALUES (?, ?)",
            ("sid", "{not json"),
        )
        conn.commit()
    history.add_message("assistant", "also")
    loaded = history.get_messages()
    assert [row["content"] for row in loaded] == ["keep", "also"]
    assert all("tool_calls" not in row for row in loaded)


def test_json_history_clear_replaces_messages(tmp_path, monkeypatch):
    db_path = str(tmp_path / "writeragent_history.db")
    jh = JSONHistory("test-session", db_path)

    jh.add_message("user", "first message")
    assert len(jh.get_messages()) == 1

    # replace_messages([]) replaces the file instead of swallowing an os.remove error
    def failing_remove(*args, **kwargs):
        raise OSError("Permission denied")

    monkeypatch.setattr(os, "remove", failing_remove)
    jh.replace_messages([])
    assert jh.get_messages() == []


def test_json_history_replace_messages_replaces_the_file(tmp_path):
    history = JSONHistory("session_abc", str(tmp_path / "writeragent_history.db"))
    history.add_message("user", "old")
    history.add_message("assistant", "older")
    history.replace_messages([{"role": "user", "content": "next", "tool_calls": [{"id": "call-2"}]}])
    assert history.get_messages() == [{"role": "user", "content": "next", "tool_calls": [{"id": "call-2"}]}]
    leftovers = [name for name in os.listdir(history.history_dir) if name.startswith(".history-")]
    assert leftovers == []


def test_sqlite_history_replace_messages_keeps_other_sessions(tmp_path):
    from plugin.chatbot.history_db import SQLite3History

    db_path = str(tmp_path / "history.db")
    history = SQLite3History("sid", db_path)
    other = SQLite3History("other", db_path)
    history.add_message("user", "old")
    other.add_message("user", "keep")
    history.replace_messages([{"role": "assistant", "content": "next", "tool_calls": [{"id": "call-2"}]}])
    assert history.get_messages() == [{"role": "assistant", "content": "next", "tool_calls": [{"id": "call-2"}]}]
    assert other.get_messages() == [{"role": "user", "content": "keep"}]
    history.replace_messages([])
    assert history.get_messages() == []
    assert other.get_messages() == [{"role": "user", "content": "keep"}]


def test_sqlite_update_last_user_content(tmp_path):
    from plugin.chatbot.history_db import SQLite3History
    import sqlite3

    db_path = str(tmp_path / "history.db")
    history = SQLite3History("sid_main", db_path)
    other = SQLite3History("sid_other", db_path)

    history.add_message("system", "sys prompt")
    history.add_message("user", "first user query")
    history.add_message("assistant", "response text")
    other.add_message("user", "other query")

    # Fetch original row ids for history
    with sqlite3.connect(db_path) as conn:
        rows_before = conn.execute(
            "SELECT id, message FROM message_store WHERE session_id = 'sid_main' ORDER BY id ASC"
        ).fetchall()
    asst_id_before = rows_before[2][0]

    history.update_last_user_content("updated user query")

    with sqlite3.connect(db_path) as conn:
        rows_after = conn.execute(
            "SELECT id, message FROM message_store WHERE session_id = 'sid_main' ORDER BY id ASC"
        ).fetchall()
    asst_id_after = rows_after[2][0]

    assert asst_id_after == asst_id_before
    assert history.get_messages() == [
        {"role": "system", "content": "sys prompt"},
        {"role": "user", "content": "updated user query"},
        {"role": "assistant", "content": "response text"},
    ]
    assert other.get_messages() == [{"role": "user", "content": "other query"}]


def test_json_update_last_user_content(tmp_path):
    history = JSONHistory("session_json", str(tmp_path / "writeragent_history.db"))
    history.add_message("system", "sys prompt")
    history.add_message("user", "original user")
    history.add_message("assistant", "asst text")

    history.update_last_user_content("modified user")

    assert history.get_messages() == [
        {"role": "system", "content": "sys prompt"},
        {"role": "user", "content": "modified user"},
        {"role": "assistant", "content": "asst text"},
    ]


def test_fork_doc_chat_history_ignores_system_only_destination(tmp_path, monkeypatch):
    import plugin.chatbot.history_db
    from plugin.chatbot.history_db import fork_doc_chat_history, get_chat_history

    db_path = str(tmp_path / "writeragent_history.db")
    monkeypatch.setattr(plugin.chatbot.history_db, "_get_db_path", lambda: db_path)

    get_chat_history("test-old").add_message("user", "this should copy")
    # Clear seeds a system prompt; that alone is not a conversation to preserve.
    get_chat_history("test-new").add_message("system", "seeded prompt")

    fork_doc_chat_history("test-old", "test-new", reopening=False)

    msgs = get_chat_history("test-new").get_messages()
    assert [m["content"] for m in msgs] == ["this should copy"]


def test_fork_doc_chat_history_reopen_does_not_recopy_cleared_destination(tmp_path, monkeypatch):
    """Reopening must not copy a source onto a destination that was already copied from it."""
    import plugin.chatbot.history_db
    from plugin.chatbot.history_db import fork_doc_chat_history, get_chat_history

    db_path = str(tmp_path / "writeragent_history.db")
    monkeypatch.setattr(plugin.chatbot.history_db, "_get_db_path", lambda: db_path)

    get_chat_history("test-old").add_message("user", "cleared later")
    assert fork_doc_chat_history("test-old", "test-new", reopening=False) is True
    get_chat_history("test-new").replace_messages([{"role": "system", "content": "seeded prompt"}])

    assert fork_doc_chat_history("test-old", "test-new", reopening=True) is False
    assert [m.get("content") for m in get_chat_history("test-new").get_messages()] == ["seeded prompt"]

    # Save As still copies onto a cleared destination that was copied from this source.
    assert fork_doc_chat_history("test-old", "test-new", reopening=False) is True
    assert [m.get("content") for m in get_chat_history("test-new").get_messages()] == ["cleared later"]
