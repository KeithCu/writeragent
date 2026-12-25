# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scripts/translate_missing.py, and checks of the shipped .po catalogs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any
from unittest.mock import patch

import polib
import pytest

from plugin.chatbot import slash_commands
from plugin.framework.client.llm_client import LlmClient as RealLlmClient
from plugin.framework.errors import NetworkError
from scripts import translate_missing as tm

_CATALOGS = sorted((Path(__file__).parents[2] / "locales").glob("*/LC_MESSAGES/writeragent.po"))


class _FakeLlmClient:
    """Test double at the LlmClient boundary that records init config and call args."""

    instances: list[_FakeLlmClient] = []
    response_factory: Any = None
    lock = threading.Lock()

    def __init__(
        self,
        config: dict[str, Any],
        ctx: Any,
        *,
        register_with_send: bool = True,
    ) -> None:
        self.config = dict(config)
        self.ctx = ctx
        self.register_with_send = register_with_send
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        with self.lock:
            self.instances.append(self)

    def request_with_tools(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int = 512,
        tools: Any = None,
        stream: bool = False,
        model: str | None = None,
        prepend_dev_build_system_prefix: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        call_info = {
            "messages": messages,
            "max_tokens": max_tokens,
            "tools": tools,
            "stream": stream,
            "model": model,
            "prepend_dev_build_system_prefix": prepend_dev_build_system_prefix,
            **kwargs,
        }
        self.calls.append(call_info)
        return type(self).response_factory(self, call_info)

    def close_connection(self) -> None:
        self.closed = True


@pytest.fixture
def fake_llm_client(monkeypatch: pytest.MonkeyPatch) -> type[_FakeLlmClient]:
    _FakeLlmClient.instances = []
    _FakeLlmClient.response_factory = lambda client, call: {
        "role": "assistant",
        "content": "[]",
        "tool_calls": None,
        "finish_reason": "stop",
        "images": [],
        "usage": {},
        "model": call["model"],
    }
    monkeypatch.setattr(tm, "LlmClient", _FakeLlmClient)
    return _FakeLlmClient


def _write_po(path: Path, entries: list[tuple[str, str, list[str]]]) -> Path:
    po = polib.POFile()
    po.metadata = {"Content-Type": "text/plain; charset=UTF-8"}
    for msgid, msgstr, flags in entries:
        po.append(polib.POEntry(msgid=msgid, msgstr=msgstr, flags=list(flags)))
    po.save(str(path))
    return path


def _translate_into_po(
    po_path: Path,
    msgids: list[str],
    *,
    lang: str = "fr",
    model: str = tm.DEFAULT_TRANSLATE_MODEL,
    api_key: str | None = "test-gemini-key",
) -> None:
    translations = tm.translate_batch_worker(msgids, lang, model=model, api_key=api_key)
    if translations:
        tm.update_po_file(str(po_path), translations)


def test_client_built_with_gemini_config_and_env_key(
    fake_llm_client: type[_FakeLlmClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "env-gemini-key")
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps(["Enregistrer"]),
        "finish_reason": "stop",
    }

    res = tm.call_translate_batch(["Save"], "fr")
    assert res == ["Enregistrer"]
    assert len(fake_llm_client.instances) == 1

    inst = fake_llm_client.instances[0]
    assert inst.ctx is None
    assert inst.register_with_send is False
    assert inst.config["endpoint"] == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert inst.config["api_key"] == "env-gemini-key"
    assert inst.config["model"] == "gemini-3.8-flash"
    assert inst.config["reasoning_effort"] == "medium"
    assert inst.config["request_timeout"] == 120
    assert inst.closed is True

    assert len(inst.calls) == 1
    call = inst.calls[0]
    assert call["stream"] is False
    assert call["tools"] is None
    assert call["max_tokens"] >= 4096
    assert call["model"] == "gemini-3.8-flash"
    assert call["prepend_dev_build_system_prefix"] is False
    # Verify our test double's recorded arguments still match the real LlmClient signatures.
    inspect.signature(RealLlmClient.__init__).bind(None, inst.config, inst.ctx, register_with_send=inst.register_with_send)
    inspect.signature(RealLlmClient.request_with_tools).bind(None, **call)


def test_cli_api_key_and_model_override(
    fake_llm_client: type[_FakeLlmClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "env-gemini-key")
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps(["Speichern"]),
        "finish_reason": "stop",
    }

    res = tm.call_translate_batch(["Save"], "de", model="gemini-3.8-pro", api_key="cli-override-key")
    assert res == ["Speichern"]
    inst = fake_llm_client.instances[0]
    assert inst.config["api_key"] == "cli-override-key"
    assert inst.config["model"] == "gemini-3.8-pro"
    assert inst.calls[0]["model"] == "gemini-3.8-pro"


def test_missing_api_key_makes_no_request(
    fake_llm_client: type[_FakeLlmClient],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with patch.dict(os.environ, {}, clear=True):
        with caplog.at_level(logging.ERROR, logger="translate_missing"):
            res = tm.call_translate_batch(["Save", "Open"], "fr")

    assert res == [None, None]
    assert fake_llm_client.instances == []
    assert any("GEMINI_API_KEY" in rec.getMessage() for rec in caplog.records)


def test_concurrent_batches_do_not_share_client_instances(
    fake_llm_client: type[_FakeLlmClient],
) -> None:
    barrier = threading.Barrier(4)
    seen_ids: list[int] = []
    seen_lock = threading.Lock()

    def factory(client: _FakeLlmClient, call: dict[str, Any]) -> dict[str, Any]:
        barrier.wait(timeout=5)
        with seen_lock:
            seen_ids.append(id(client))
        return {
            "role": "assistant",
            "content": json.dumps(["OK"]),
            "finish_reason": "stop",
        }

    fake_llm_client.response_factory = factory

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(tm.translate_batch_worker, [f"Item {idx}"], "fr", tm.DEFAULT_TRANSLATE_MODEL, "key")
            for idx in range(4)
        ]
        results = [f.result() for f in futures]

    assert len(results) == 4
    assert len(seen_ids) == 4
    assert len(set(seen_ids)) == 4
    assert all(inst.closed for inst in fake_llm_client.instances)


def test_client_exception_leaves_batch_untranslated_and_redacts_key(
    fake_llm_client: type[_FakeLlmClient],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    po_path = _write_po(tmp_path / "writeragent.po", [("Save", "", [])])
    before_bytes = po_path.read_bytes()
    secret_key = "AIza-super-secret-test-key"

    def raise_429(client: _FakeLlmClient, call: dict[str, Any]) -> dict[str, Any]:
        raise NetworkError(f"HTTP 429 Too Many Requests (key={secret_key})")

    fake_llm_client.response_factory = raise_429

    with caplog.at_level(logging.ERROR, logger="translate_missing"):
        _translate_into_po(po_path, ["Save"], api_key=secret_key)

    assert po_path.read_bytes() == before_bytes
    assert polib.pofile(str(po_path)).find("Save").msgstr == ""
    assert any("429" in rec.getMessage() for rec in caplog.records)
    assert all(secret_key not in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(
            {"role": "assistant", "content": json.dumps(["Enregistrer {0}"]), "finish_reason": "length"},
            id="finish_reason_length",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps(["Enregistrer {0}"]), "finish_reason": "content_filter"},
            id="finish_reason_content_filter",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps(["Enregistrer {0}"])},
            id="finish_reason_missing",
        ),
        pytest.param(
            {"role": "assistant", "content": "", "finish_reason": "stop"},
            id="empty_content",
        ),
        pytest.param(
            {"role": "assistant", "content": "   \n ", "finish_reason": "stop"},
            id="whitespace_content",
        ),
        pytest.param(
            {"role": "assistant", "content": '["Enregistrer {0}', "finish_reason": "stop"},
            id="truncated_malformed_json",
        ),
        pytest.param(
            {"role": "assistant", "content": '{"error": "bad gateway"}', "finish_reason": "stop"},
            id="json_object_instead_of_array",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps(["Enregistrer {0}", "Extra"]), "finish_reason": "stop"},
            id="wrong_array_length",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps([None]), "finish_reason": "stop"},
            id="null_element",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps([42]), "finish_reason": "stop"},
            id="number_element",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps([True]), "finish_reason": "stop"},
            id="boolean_element",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps([{"text": "Enregistrer {0}"}]), "finish_reason": "stop"},
            id="object_element",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps([["Enregistrer {0}"]]), "finish_reason": "stop"},
            id="nested_array_element",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps([""]), "finish_reason": "stop"},
            id="empty_translation_for_nonempty_source",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps(["   "]), "finish_reason": "stop"},
            id="whitespace_translation_for_nonempty_source",
        ),
        pytest.param(
            {"role": "assistant", "content": json.dumps(["Enregistrer"]), "finish_reason": "stop"},
            id="dropped_placeholder",
        ),
    ],
)
def test_invalid_responses_leave_po_unchanged(
    fake_llm_client: type[_FakeLlmClient],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    response: dict[str, Any],
) -> None:
    po_path = _write_po(tmp_path / "writeragent.po", [("Save {0}", "", [])])
    before_bytes = po_path.read_bytes()

    fake_llm_client.response_factory = lambda client, call: response
    with caplog.at_level(logging.ERROR, logger="translate_missing"):
        _translate_into_po(po_path, ["Save {0}"])

    assert len(fake_llm_client.instances) == 1
    assert len(fake_llm_client.instances[0].calls) == 1
    assert po_path.read_bytes() == before_bytes
    entry = polib.pofile(str(po_path)).find("Save {0}")
    assert entry is not None
    assert entry.msgstr == ""
    assert caplog.records


@pytest.mark.parametrize(
    ("msgid", "msgstr", "mismatch"),
    [
        ("{0} of {1}", "{1}: {0}", False),
        ("cell {0} on {1}", "cell {0 on {1}", True),
        ("cell {0}", "cell {0} {", True),
        ("failed: {1}", "failed: %1", True),
        ("%d changes", "{d} changes", True),
        ("%(cap)s or more", "%(cap)vagy", True),
        ("%(pct)s%% match", "%(pct)s% match", True),
        ("cell {0}", "cell {0} {a-b}", True),
        ("cell {0}", "cell {0} {0!x}", True),
        ("{0}", "50% {0}", False),
    ],
)
def test_placeholder_mismatch(msgid: str, msgstr: str, mismatch: bool) -> None:
    assert tm.placeholder_mismatch(msgid, msgstr) is mismatch


def test_review_suggestion_with_broken_brace_is_rejected() -> None:
    [row] = tm.merge_review_dense(
        [{"msgid": "cell {0}", "msgstr": "Zelle {0}", "fuzzy": False}],
        [{"action": "suggest", "suggested_msgstr": "Zelle {0} {", "reasoning_en": "Wording"}],
        "de",
    )
    assert row["action"] == "error"


@pytest.mark.skipif(shutil.which("msgfmt") is None, reason="msgfmt is not on PATH")
def test_check_po_rejects_broken_format_string(tmp_path: Path) -> None:
    """``placeholder_mismatch`` ignores order; only ``msgfmt -c`` sees that unnumbered directives swapped types."""
    good = _write_po(tmp_path / "good.po", [("Found %d in %s", "Found %d in %s", ["python-format"])])
    bad = _write_po(tmp_path / "bad.po", [("Found %d in %s", "In %s: %d", ["python-format"])])
    assert tm.check_po(str(good))
    assert not tm.check_po(str(bad))


def test_placeholder_mismatch_rejects_only_bad_entry_and_accepts_reordering(
    fake_llm_client: type[_FakeLlmClient],
    tmp_path: Path,
) -> None:
    msgids = [
        "Copy {0} to {1}",
        "Error: %(msg)s (%d)",
        "Saved {name} ({0} items)",
        "Cell {0}",
    ]
    po_path = _write_po(tmp_path / "writeragent.po", [(m, "", []) for m in msgids])

    # Entry 0 reorders {1} and {0} (valid), entry 1 drops %d (invalid), entry 2 matches (valid),
    # entry 3 keeps {0} but adds a brace that str.format cannot parse (invalid).
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps([
            "Vers {1} copier {0}",
            "Erreur : %(msg)s",
            "Enregistré {name} ({0} éléments)",
            "Cellule {0} {",
        ]),
        "finish_reason": "stop",
    }

    _translate_into_po(po_path, msgids)

    po = polib.pofile(str(po_path))
    assert po.find("Copy {0} to {1}").msgstr == "Vers {1} copier {0}"
    assert po.find("Error: %(msg)s (%d)").msgstr == ""
    assert po.find("Saved {name} ({0} items)").msgstr == "Enregistré {name} ({0} éléments)"
    assert po.find("Cell {0}").msgstr == ""


def test_valid_response_writes_po_and_restores_whitespace_and_clears_fuzzy(
    fake_llm_client: type[_FakeLlmClient],
    tmp_path: Path,
) -> None:
    po_path = _write_po(
        tmp_path / "writeragent.po",
        [
            ("  Save {0}\n", "Ancien", ["fuzzy"]),
            ("Line 1\nLine 2", "", []),
        ],
    )
    # Response wrapped in markdown fences and containing a literal newline inside the JSON string.
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": '```json\n["Enregistrer {0}", "Ligne 1\nLigne 2"]\n```',
        "finish_reason": "stop",
    }

    _translate_into_po(po_path, ["  Save {0}\n", "Line 1\nLine 2"])

    po = polib.pofile(str(po_path))
    e1 = po.find("  Save {0}\n")
    assert e1 is not None
    assert e1.msgstr == "  Enregistrer {0}\n"
    assert "fuzzy" not in e1.flags

    e2 = po.find("Line 1\nLine 2")
    assert e2 is not None
    assert e2.msgstr == "Ligne 1\nLigne 2"


@pytest.mark.parametrize("in_po", [True, False], ids=["existing_entry", "new_entry"])
def test_update_po_file_gives_msgstr_the_msgid_edges(tmp_path: Path, in_po: bool) -> None:
    translations = {"Save": "\nNeu\n", "\nOpen\n": "Auf"}
    entries: list[tuple[str, str, list[str]]] = [(msgid, "", []) for msgid in translations] if in_po else []
    po_path = _write_po(tmp_path / "writeragent.po", entries)

    assert tm.update_po_file(str(po_path), translations)

    po = polib.pofile(str(po_path))
    assert {e.msgid: e.msgstr for e in po} == {"Save": "Neu", "\nOpen\n": "\nAuf\n"}


@pytest.mark.parametrize("suggestion", ["\nNeu", "Neu\n"], ids=["leading", "trailing"])
def test_apply_review_drops_extra_edge_newline(tmp_path: Path, suggestion: str) -> None:
    po_path = _write_po(tmp_path / "writeragent.po", [("Save", "Alt", [])])
    row = {"msgid": "Save", "current_msgstr": "Alt", "action": "suggest", "suggested_msgstr": suggestion}

    applied, _skipped, _warnings = tm.apply_review_rows_to_po(str(po_path), [row])

    assert applied == 1
    assert polib.pofile(str(po_path)).find("Save").msgstr == "Neu"


def test_review_failed_batch_returns_error_rows_and_apply_leaves_po_unchanged(
    fake_llm_client: type[_FakeLlmClient],
    tmp_path: Path,
) -> None:
    po_path = _write_po(tmp_path / "writeragent.po", [("Save {0}", "Enregistrer {0}", [])])
    before_bytes = po_path.read_bytes()
    batch = [
        {"msgid": "Save {0}", "msgstr": "Enregistrer {0}", "fuzzy": False, "msgid_plural": None, "msgstr_plural": None},
    ]

    # Case 1: client exception
    def raise_err(client: _FakeLlmClient, call: dict[str, Any]) -> dict[str, Any]:
        raise NetworkError("HTTP 503 Service Unavailable")

    fake_llm_client.response_factory = raise_err
    rows = tm.call_review_batch(batch, "fr", model="gemini-3.8-pro", api_key="test-key")
    assert len(rows) == 1
    assert rows[0]["action"] == "error"

    # Case 2: finish_reason == "length"
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps([{"index": 1, "action": "ok", "reasoning_en": tm.REVIEW_NO_ERRORS}]),
        "finish_reason": "length",
    }
    rows_len = tm.call_review_batch(batch, "fr", model="gemini-3.8-pro", api_key="test-key")
    assert rows_len[0]["action"] == "error"

    # Case 3: malformed action, non-object element, or suggestion dropping placeholder becomes error, never ok
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps([{"index": 1, "action": "suggest", "suggested_msgstr": "Enregistrer", "reasoning_en": "bad"}]),
        "finish_reason": "stop",
    }
    rows_ph = tm.call_review_batch(batch, "fr", model="gemini-3.8-pro", api_key="test-key")
    assert rows_ph[0]["action"] == "error"

    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps([{"index": 1, "action": "bogus"}]),
        "finish_reason": "stop",
    }
    rows_bad_act = tm.call_review_batch(batch, "fr", model="gemini-3.8-pro", api_key="test-key")
    assert rows_bad_act[0]["action"] == "error"

    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps([None]),
        "finish_reason": "stop",
    }
    rows_null = tm.call_review_batch(batch, "fr", model="gemini-3.8-pro", api_key="test-key")
    assert rows_null[0]["action"] == "error"

    all_rows = rows + rows_len + rows_ph + rows_bad_act + rows_null
    applied, skipped, _warns = tm.apply_review_rows_to_po(str(po_path), all_rows)
    assert applied == 0
    assert skipped == 5
    assert po_path.read_bytes() == before_bytes


def test_review_cli_requires_model_and_records_gemini_endpoint(
    fake_llm_client: type[_FakeLlmClient],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.argv", ["translate_missing.py", "--review"])
    with pytest.raises(SystemExit) as exc_info:
        tm.main()
    assert exc_info.value.code == 2

    locales_dir = tmp_path / "locales" / "fr" / "LC_MESSAGES"
    locales_dir.mkdir(parents=True)
    _write_po(locales_dir / "writeragent.po", [("Save", "Enregistrer", [])])
    out_json = tmp_path / "review.json"

    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps([{"index": 1, "action": "ok", "reasoning_en": tm.REVIEW_NO_ERRORS}]),
        "finish_reason": "stop",
    }

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(
        "sys.argv",
        [
            "translate_missing.py",
            "--review",
            "--model",
            "gemini-3.8-pro",
            "--lang",
            "fr",
            "--skip-initial-status",
            "--delay",
            "0",
            "--output",
            str(out_json),
        ],
    )
    tm.main()

    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["endpoint"] == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert report["model"] == "gemini-3.8-pro"
    assert report["reviewed_string_count"] == 1
    assert report["suggestions"] == []


def test_execute_cli_without_api_key_logs_once_and_exits_early(
    fake_llm_client: type[_FakeLlmClient],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locales_dir = tmp_path / "locales" / "fr" / "LC_MESSAGES"
    locales_dir.mkdir(parents=True)
    _write_po(tmp_path / "locales" / "writeragent.pot", [("Save", "", []), ("Open", "", [])])
    _write_po(locales_dir / "writeragent.po", [("Save", "", []), ("Open", "", [])])

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        ["translate_missing.py", "--execute", "--lang", "fr", "--batch-size", "1", "--skip-initial-status", "--delay", "0"],
    )
    with patch.dict(os.environ, {}, clear=True):
        with caplog.at_level(logging.ERROR, logger="translate_missing"):
            with pytest.raises(SystemExit) as exc_info:
                tm.main()

    assert exc_info.value.code == 1
    assert fake_llm_client.instances == []
    key_errors = [rec for rec in caplog.records if "GEMINI_API_KEY" in rec.getMessage()]
    assert len(key_errors) == 1


def _setup_execute_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    msgids: list[str],
    *,
    batch_size: int = 1,
) -> Path:
    locales_dir = tmp_path / "locales" / "fr" / "LC_MESSAGES"
    locales_dir.mkdir(parents=True)
    entries = [(m, "", []) for m in msgids]
    _write_po(tmp_path / "locales" / "writeragent.pot", entries)
    po_path = _write_po(locales_dir / "writeragent.po", entries)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(
        "sys.argv",
        [
            "translate_missing.py",
            "--execute",
            "--lang",
            "fr",
            "--batch-size",
            str(batch_size),
            "--jobs",
            "1",
            "--skip-initial-status",
            "--delay",
            "0",
        ],
    )
    return po_path


def test_execute_exits_nonzero_when_all_batches_rejected(
    fake_llm_client: type[_FakeLlmClient],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    po_path = _setup_execute_cli(tmp_path, monkeypatch, ["Save", "Open"], batch_size=1)
    before_bytes = po_path.read_bytes()
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps(["Enregistrer"]),
        "finish_reason": "length",
    }

    with pytest.raises(SystemExit) as exc_info:
        tm.main()

    assert exc_info.value.code == 1
    assert po_path.read_bytes() == before_bytes
    assert "Summary: 2/2 batches rejected, 2 entries rejected." in capsys.readouterr().out


def test_execute_saves_good_batch_and_exits_nonzero_when_any_batch_rejected(
    fake_llm_client: type[_FakeLlmClient],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    po_path = _setup_execute_cli(tmp_path, monkeypatch, ["Save", "Open"], batch_size=1)

    def factory(client: _FakeLlmClient, call: dict[str, Any]) -> dict[str, Any]:
        prompt = call["messages"][0]["content"]
        if '"Save"' in prompt:
            return {"role": "assistant", "content": json.dumps(["Enregistrer"]), "finish_reason": "stop"}
        return {"role": "assistant", "content": "not json", "finish_reason": "stop"}

    fake_llm_client.response_factory = factory

    with pytest.raises(SystemExit) as exc_info:
        tm.main()

    assert exc_info.value.code == 1
    po = polib.pofile(str(po_path))
    assert po.find("Save").msgstr == "Enregistrer"
    assert po.find("Open").msgstr == ""
    assert "Summary: 1/2 batches rejected, 1 entries rejected." in capsys.readouterr().out


def test_execute_exits_zero_on_single_entry_rejection_and_reports_total(
    fake_llm_client: type[_FakeLlmClient],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    po_path = _setup_execute_cli(tmp_path, monkeypatch, ["Save {0}", "Open {0}"], batch_size=2)
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps(["Enregistrer {0}", "Ouvrir"]),
        "finish_reason": "stop",
    }

    tm.main()

    po = polib.pofile(str(po_path))
    assert po.find("Save {0}").msgstr == "Enregistrer {0}"
    assert po.find("Open {0}").msgstr == ""
    assert "Summary: 0/1 batches rejected, 1 entries rejected." in capsys.readouterr().out


def test_execute_exits_zero_when_all_batches_succeed(
    fake_llm_client: type[_FakeLlmClient],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    po_path = _setup_execute_cli(tmp_path, monkeypatch, ["Save", "Open"], batch_size=2)
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps(["Enregistrer", "Ouvrir"]),
        "finish_reason": "stop",
    }

    tm.main()

    po = polib.pofile(str(po_path))
    assert po.find("Save").msgstr == "Enregistrer"
    assert po.find("Open").msgstr == "Ouvrir"
    assert "Summary: 0/1 batches rejected, 0 entries rejected." in capsys.readouterr().out


def test_execute_exits_nonzero_when_msgfmt_fails(
    fake_llm_client: type[_FakeLlmClient],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    po_path = _setup_execute_cli(tmp_path, monkeypatch, ["Save"])
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps(["Enregistrer"]),
        "finish_reason": "stop",
    }

    def failing_msgfmt(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", failing_msgfmt)

    with caplog.at_level(logging.ERROR, logger="translate_missing"):
        with pytest.raises(SystemExit) as exc_info:
            tm.main()

    assert exc_info.value.code == 1
    # The accepted translation stays saved even though its catalog did not compile.
    assert polib.pofile(str(po_path)).find("Save").msgstr == "Enregistrer"
    assert any("msgfmt failed" in rec.getMessage() for rec in caplog.records)


def test_execute_checks_up_to_date_catalog_without_writing_mo(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    po_path = _setup_execute_cli(tmp_path, monkeypatch, ["Save"])
    _write_po(po_path, [("Save", "Enregistrer", [])])
    cmds: list[list[str]] = []

    def failing_msgfmt(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", failing_msgfmt)

    with pytest.raises(SystemExit) as exc_info:
        tm.main()

    assert exc_info.value.code == 1
    assert "msgfmt failed" in caplog.text
    # compile_translations.py owns the .mo files.
    assert [cmd[cmd.index("-o") + 1] for cmd in cmds] == [os.devnull]


def test_execute_saves_every_locale_when_msgfmt_is_missing(
    fake_llm_client: type[_FakeLlmClient],
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fr_po = _setup_execute_cli(tmp_path, monkeypatch, ["Save"])
    de_dir = tmp_path / "locales" / "de" / "LC_MESSAGES"
    de_dir.mkdir(parents=True)
    de_po = _write_po(de_dir / "writeragent.po", [("Save", "", [])])
    # No --lang, so both locales are translated.
    monkeypatch.setattr(
        "sys.argv", ["translate_missing.py", "--execute", "--jobs", "1", "--skip-initial-status", "--delay", "0"]
    )
    fake_llm_client.response_factory = lambda client, call: {
        "role": "assistant",
        "content": json.dumps(["Translated"]),
        "finish_reason": "stop",
    }

    def missing_msgfmt(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    monkeypatch.setattr(subprocess, "run", missing_msgfmt)

    with pytest.raises(SystemExit) as exc_info:
        tm.main()

    assert exc_info.value.code == 1
    for po_path in (de_po, fr_po):
        assert polib.pofile(str(po_path)).find("Save").msgstr == "Translated"
    assert "Summary: 0/2 batches rejected" in capsys.readouterr().out


def test_apply_review_exits_nonzero_when_msgfmt_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    de_dir = tmp_path / "locales" / "de" / "LC_MESSAGES"
    de_dir.mkdir(parents=True)
    po_path = _write_po(de_dir / "writeragent.po", [("Save", "Alt", [])])
    review_json = tmp_path / "review.json"
    row = {"locale": "de", "msgid": "Save", "current_msgstr": "Alt", "action": "suggest", "suggested_msgstr": "Neu"}
    review_json.write_text(json.dumps({"suggestions": [row]}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sys.argv",
        ["translate_missing.py", "--apply-review", "de", "--review-json", str(review_json), "--skip-initial-status"],
    )

    def failing_msgfmt(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", failing_msgfmt)

    with pytest.raises(SystemExit) as exc_info:
        tm.main()

    assert exc_info.value.code == 1
    assert polib.pofile(str(po_path)).find("Save").msgstr == "Neu"


def test_execute_counts_worker_exception_as_rejected_batch(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    po_path = _setup_execute_cli(tmp_path, monkeypatch, ["Save", "Open"], batch_size=2)
    before_bytes = po_path.read_bytes()

    def boom(*args: Any, **kwargs: Any) -> dict[str, str]:
        raise RuntimeError("worker crash")

    monkeypatch.setattr(tm, "translate_batch_worker", boom)

    with pytest.raises(SystemExit) as exc_info:
        tm.main()

    assert exc_info.value.code == 1
    assert po_path.read_bytes() == before_bytes
    assert "Summary: 1/1 batches rejected, 2 entries rejected." in capsys.readouterr().out


def test_shipped_catalogs_are_found() -> None:
    """An empty glob would make every per-catalog test below pass without checking anything."""
    assert _CATALOGS


@pytest.mark.parametrize("path", _CATALOGS, ids=lambda p: p.parts[-3])
def test_shipped_catalog_keeps_placeholders(path: Path) -> None:
    bad = [
        (entry.msgid, entry.msgstr)
        for entry in polib.pofile(str(path))
        if entry.msgstr and tm.placeholder_mismatch(entry.msgid, entry.msgstr)
    ]
    assert bad == []


@pytest.mark.parametrize("path", _CATALOGS, ids=lambda p: p.parts[-3])
def test_shipped_catalog_slash_aliases_are_unique(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two commands sharing an alias both run the earlier one, so ``/compact`` would summarize."""
    msgstrs = {entry.msgid: entry.msgstr for entry in polib.pofile(str(path))}
    monkeypatch.setattr(slash_commands, "_", lambda msgid: msgstrs.get(msgid) or msgid)
    commands_by_alias: dict[str, list[str]] = {}
    for cmd in slash_commands.SLASH_COMMANDS:
        for alias in slash_commands.slash_command_tokens(cmd):
            commands_by_alias.setdefault(alias, []).append(cmd.name)
    assert {alias: names for alias, names in commands_by_alias.items() if len(names) > 1} == {}


@pytest.mark.skipif(shutil.which("msgfmt") is None, reason="msgfmt is not on PATH")
@pytest.mark.parametrize("path", _CATALOGS, ids=lambda p: p.parts[-3])
def test_shipped_catalog_passes_msgfmt_check(path: Path) -> None:
    assert tm.check_po(str(path))
