# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Harper LSP client, binary install, and in-process runtime."""

from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch
import json
import os
import queue
import ssl
import subprocess
import threading
import time
import urllib.error
from typing import Any, cast
import pytest

from plugin.contrib.lsp.json_rpc_framing import read_exactly
from plugin.writer.locale.harper import (
    HarperLockTimeoutError,
    HarperLSClient,
    HarperRuntimeState,
    HarperSuggestionsError,
    _harper_lsp_settings,
    harper_try_lint,
    lsp_range_to_offset,
    maybe_start_harper_async,
    shutdown_harper_runtime,
)
from plugin.writer.locale.harper_binary import (
    HarperReleaseAsset,
    _fetch_latest_release_asset,
    _read_installed_version,
)
import plugin.writer.locale.harper as harper_module
import plugin.writer.locale.harper_binary as harper_binary_module


def _join_harper_proofread_threads() -> None:
    """Join the delayed PROOFREAD_AGAIN thread after the runtime has stopped it."""
    for thread in threading.enumerate():
        if thread.name == "harper-proofread-again":
            thread.join(timeout=1.0)


@pytest.fixture(autouse=True)
def _reset_harper_client_cache() -> None:
    """Each run_harper_lint test owns a fresh LSP client and mocked stdout stream."""
    shutdown_harper_runtime()
    _join_harper_proofread_threads()
    yield
    shutdown_harper_runtime()
    _join_harper_proofread_threads()
    from plugin.writer.locale.grammar_obs import set_grammar_status

    set_grammar_status(None)


def test_lsp_range_to_offset_single_line() -> None:
    """Fast path: typical one-line sentence with no embedded newlines."""
    text = "This is a test sentence."
    assert lsp_range_to_offset(text, 0, 0) == 0
    assert lsp_range_to_offset(text, 0, 5) == 5  # space after "This"
    assert lsp_range_to_offset(text, 0, len(text)) == len(text)
    assert lsp_range_to_offset(text, 0, len(text) + 10) == len(text)  # clamp past end
    assert lsp_range_to_offset(text, 1, 0) == len(text)  # only one line
    assert lsp_range_to_offset("", 0, 0) == 0


def test_lsp_range_to_offset_multiline() -> None:
    """Multiline path: soft breaks and explicit line breaks inside one sentence."""
    text = "hello\nworld\n!"
    assert lsp_range_to_offset(text, 0, 0) == 0
    assert lsp_range_to_offset(text, 0, 5) == 5  # newline after "hello"
    assert lsp_range_to_offset(text, 1, 0) == 6  # start of "world"
    assert lsp_range_to_offset(text, 1, 5) == 11  # newline after "world"
    assert lsp_range_to_offset(text, 2, 0) == 12  # start of "!"
    assert lsp_range_to_offset(text, 5, 0) == len(text)  # line out of range

    soft_break = "Hello,\nworld."
    assert lsp_range_to_offset(soft_break, 1, 0) == 7  # "world."
    assert lsp_range_to_offset(soft_break, 1, 5) == 12  # end of "world."


def test_lsp_range_to_offset_crlf() -> None:
    """Multiline path must count \\r\\n terminators (splitlines keepends)."""
    text = "a\r\nb"
    assert lsp_range_to_offset(text, 0, 0) == 0
    assert lsp_range_to_offset(text, 1, 0) == 3  # start of "b"


def test_lsp_range_to_offset_utf16_surrogate_pair() -> None:
    """LSP character offsets count UTF-16 code units, not Python code points."""
    text = "a👋b"
    assert lsp_range_to_offset(text, 0, 0) == 0
    assert lsp_range_to_offset(text, 0, 1) == 1  # after "a"
    assert lsp_range_to_offset(text, 0, 3) == 2  # after emoji (2 UTF-16 units)
    assert lsp_range_to_offset(text, 0, 4) == 3  # start of "b"


def _make_lsp_chunk(body: bytes) -> bytes:
    return f"Content-Length: {len(body)}\r\n\r\n".encode("utf-8") + body


def _mock_harper_lsp_stream(responses: list[bytes]) -> MagicMock:
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    stream = BytesIO(b"".join(responses))
    mock_proc.stdout.readline = stream.readline
    mock_proc.stdout.read = stream.read
    return mock_proc


def _lint_with_locked_client(text: str, *, bcp47: str = "en-US") -> dict[str, Any]:
    client = HarperLSClient("/bin/harper-ls", bcp47="en-US")
    with harper_module.runtime.lock:
        return harper_module.runtime._lint_with_client(client, text, bcp47=bcp47)


def test_harper_lsp_settings_dialect_mapping() -> None:
    assert _harper_lsp_settings("en-GB", "/tmp")["harper-ls"]["dialect"] == "British"
    assert _harper_lsp_settings("en-AU", "/tmp")["harper-ls"]["dialect"] == "Australian"
    assert _harper_lsp_settings("en-CA", "/tmp")["harper-ls"]["dialect"] == "Canadian"
    assert _harper_lsp_settings("en-IN", "/tmp")["harper-ls"]["dialect"] == "Indian"
    assert _harper_lsp_settings("en-US", "/tmp")["harper-ls"]["dialect"] == "American"
    assert _harper_lsp_settings("en-GB", "/tmp")["harper-ls"]["userDictPath"] == str(Path("/tmp") / "harper-dictionary.txt")

def test_apply_bcp47_reopens_document_under_new_uri() -> None:
    """A dialect or language change must not let harper-ls's unversioned republish answer the next lint."""
    with patch.object(HarperLSClient, "_initialize", lambda self: None):
        client = HarperLSClient("/bin/harper-ls", bcp47="en-US")
    client._doc_opened = True
    old_uri = client.uri
    sent: list[dict[str, Any]] = []
    with patch.object(client, "_write", sent.append):
        client._apply_bcp47("en-GB")
    assert [m["method"] for m in sent] == ["textDocument/didClose", "workspace/didChangeConfiguration"]
    assert sent[0]["params"]["textDocument"]["uri"] == old_uri
    assert sent[1]["params"]["settings"]["harper-ls"]["dialect"] == "British"
    assert client.uri != old_uri
    assert client._doc_opened is False
    sent.clear()
    with patch.object(client, "_write", sent.append):
        client._apply_bcp47("en-GB")
    assert sent == []


@patch("subprocess.Popen")
def test_harper_ls_client_and_check(mock_popen: MagicMock) -> None:
    mock_popen.return_value = _mock_harper_lsp_stream(
        [
            _make_lsp_chunk(
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}).encode("utf-8")
            ),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": {
                            "uri": "file:///tmp/writeragent_harper_lint_123.txt",
                            "version": 0,
                            "diagnostics": [
                                {
                                    "code": "SomeOldCode",
                                    "message": "Old warning",
                                    "range": {
                                        "start": {"line": 0, "character": 0},
                                        "end": {"line": 0, "character": 4},
                                    },
                                    "severity": 4,
                                    "source": "Harper",
                                }
                            ],
                        },
                    }
                ).encode("utf-8")
            ),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": {
                            "uri": "file:///tmp/writeragent_harper_lint_123.txt",
                            "version": 1,
                            "diagnostics": [
                                {
                                    "code": "SentenceCapitalization",
                                    "message": "Start with capital letter",
                                    "range": {
                                        "start": {"line": 0, "character": 0},
                                        "end": {"line": 0, "character": 4},
                                    },
                                    "severity": 4,
                                    "source": "Harper",
                                }
                            ],
                        },
                    }
                ).encode("utf-8")
            ),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "result": [
                            {
                                "kind": "quickfix",
                                "title": "Replace with: “This”",
                                "edit": {
                                    "changes": {
                                        "file:///tmp/writeragent_harper_lint_123.txt": [
                                            {
                                                "newText": "This",
                                                "range": {
                                                    "start": {"line": 0, "character": 0},
                                                    "end": {"line": 0, "character": 4},
                                                },
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                ).encode("utf-8")
            ),
            _make_lsp_chunk(json.dumps({"jsonrpc": "2.0", "id": 3, "result": None}).encode("utf-8")),
        ]
    )

    with patch("time.time_ns", return_value=123):
        res = _lint_with_locked_client("this is text")

    assert "errors" in res
    assert len(res["errors"]) == 1
    err = res["errors"][0]
    assert err["wrong"] == "this"
    assert err["correct"] == "This"
    assert err["n_error_start"] == 0
    assert err["n_error_length"] == 4
    assert err["rule_identifier"] == "harper||SentenceCapitalization"
    assert err["suggestions"] == ["This"]


@patch("subprocess.Popen")
def test_harper_check_soft_line_break_offsets(mock_popen: MagicMock) -> None:
    """Diagnostic on line 1 maps to offset after embedded newline in one sentence."""
    mock_popen.return_value = _mock_harper_lsp_stream(
        [
            _make_lsp_chunk(
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}).encode("utf-8")
            ),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": {
                            "uri": "file:///tmp/writeragent_harper_lint_123.txt",
                            "version": 1,
                            "diagnostics": [
                                {
                                    "code": "SentenceCapitalization",
                                    "message": "Start with capital letter",
                                    "range": {
                                        "start": {"line": 1, "character": 0},
                                        "end": {"line": 1, "character": 5},
                                    },
                                    "severity": 4,
                                    "source": "Harper",
                                }
                            ],
                        },
                    }
                ).encode("utf-8")
            ),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "result": [
                            {
                                "kind": "quickfix",
                                "title": "Replace with: World",
                                "edit": {
                                    "changes": {
                                        "file:///tmp/writeragent_harper_lint_123.txt": [
                                            {
                                                "newText": "World",
                                                "range": {
                                                    "start": {"line": 1, "character": 0},
                                                    "end": {"line": 1, "character": 5},
                                                },
                                            }
                                        ]
                                    }
                                },
                            }
                        ],
                    }
                ).encode("utf-8")
            ),
            _make_lsp_chunk(json.dumps({"jsonrpc": "2.0", "id": 3, "result": None}).encode("utf-8")),
        ]
    )

    sentence = "Hello,\nworld."
    with patch("time.time_ns", return_value=123):
        res = _lint_with_locked_client(sentence)

    assert len(res["errors"]) == 1
    err = res["errors"][0]
    assert err["wrong"] == "world"
    assert err["n_error_start"] == 7
    assert err["n_error_length"] == 5
    assert err["correct"] == "World"


@patch("subprocess.Popen")
def test_harper_ls_timeout(mock_popen: MagicMock) -> None:
    mock_popen.return_value = _mock_harper_lsp_stream(
        [_make_lsp_chunk(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}).encode("utf-8"))]
    )

    client = HarperLSClient("/bin/harper-ls", bcp47="en-US")

    with patch.object(client.stdout_queue, "get", side_effect=queue.Empty):
        with pytest.raises(TimeoutError):
            client.lint("test text", bcp47="en-US")


def _bare_harper_client() -> HarperLSClient:
    """Client shell for queue tests. Does not spawn harper-ls."""
    client = HarperLSClient.__new__(HarperLSClient)
    client.proc = MagicMock()
    client.proc.poll.return_value = None
    client._bcp47 = "en-US"
    client.user_config_dir = ""
    client._lsp_settings = {}
    client.heartbeat_fn = None
    client._doc_opened = True
    client._doc_version = 0
    client._lint_cancel = None
    client.uri = "file:///tmp/writeragent_harper_lint_eof.txt"
    client.request_id = 0
    client.stdout_queue = queue.Queue()
    client.stdout_thread = None
    client.binary_path = "/bin/harper-ls"
    return client


def _ready_runtime(client: HarperLSClient | MagicMock, binary: str = "/bin/harper-ls") -> None:
    """READY through ensure_body: *client* is what HarperLSClient() would build."""
    with (
        patch.object(harper_module, "get_harper_binary", return_value=binary),
        patch.object(harper_module, "HarperLSClient", return_value=client),
        patch.object(harper_module, "_schedule_proofread_again"),
    ):
        harper_module.runtime.ensure_body("/tmp", "en-US")
    assert harper_module.runtime.is_ready()


def _failed_runtime(monkeypatch: pytest.MonkeyPatch, *, cooled_down: bool) -> None:
    with patch.object(harper_module, "get_harper_binary", side_effect=OSError("harper-ls missing")):
        harper_module.runtime.ensure_body("/tmp", "en-US")
    if cooled_down:
        monkeypatch.setattr(harper_module, "_HARPER_FAIL_COOLDOWN_SEC", 0.0)


def _resolving_runtime() -> None:
    with patch("plugin.framework.worker_pool.run_in_background"):
        assert harper_module.runtime.ensure_async("/tmp", "en-US")


@pytest.fixture
def ensure_jobs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run the harper-lint-wait job inline; record other submissions (the ensure job) without running them."""
    names: list[str] = []

    def fake_bg(func: Any, *args: Any, name: str | None = None, **kwargs: Any) -> MagicMock:
        if name == "harper-lint-wait":
            func(*args)
        else:
            names.append(name or "")
        return MagicMock()

    monkeypatch.setattr("plugin.framework.worker_pool.run_in_background", fake_bg)
    return names


def test_collect_diagnostics_empty_publish_is_clean() -> None:
    """A real publish with an empty list is a clean sentence, even if EOF follows."""
    client = _bare_harper_client()
    client.stdout_queue.put(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {"uri": client.uri, "version": 1, "diagnostics": []},
        }
    )
    client.stdout_queue.put(None)
    assert client._collect_diagnostics(1, time.monotonic() + 1) == []


def test_collect_diagnostics_sentinel_is_not_clean() -> None:
    client = _bare_harper_client()
    client.stdout_queue.put(None)
    with pytest.raises(RuntimeError, match="closed before publishDiagnostics"):
        client._collect_diagnostics(1, time.monotonic() + 1)


def test_collect_diagnostics_dead_process_is_not_clean() -> None:
    client = _bare_harper_client()
    client.proc.poll.return_value = 1
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="died before publishDiagnostics"):
        client._collect_diagnostics(1, time.monotonic() + 30)
    assert time.monotonic() - started < 1.0


def test_collect_diagnostics_expired_deadline_is_not_clean() -> None:
    client = _bare_harper_client()
    with pytest.raises(TimeoutError):
        client._collect_diagnostics(1, time.monotonic() - 1)


def test_lint_stdout_eof_raises_instead_of_empty() -> None:
    client = _bare_harper_client()
    client.stdout_queue.put(None)
    with patch.object(client, "_write", lambda _payload: None), pytest.raises(RuntimeError, match="closed"):
        client.lint("Hello.", bcp47="en-US")


@patch("subprocess.Popen")
def test_harper_check_empty_diagnostics(mock_popen: MagicMock) -> None:
    mock_popen.return_value = _mock_harper_lsp_stream(
        [
            _make_lsp_chunk(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}).encode("utf-8")),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": {
                            "uri": "file:///tmp/writeragent_harper_lint_123.txt",
                            "version": 1,
                            "diagnostics": [],
                        },
                    }
                ).encode("utf-8")
            ),
        ]
    )

    with patch("time.time_ns", return_value=123):
        res = _lint_with_locked_client("clean sentence.")

    assert res == {"errors": []}


@patch("subprocess.Popen")
def test_harper_check_zero_width_diagnostic(mock_popen: MagicMock) -> None:
    mock_popen.return_value = _mock_harper_lsp_stream(
        [
            _make_lsp_chunk(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}).encode("utf-8")),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": {
                            "uri": "file:///tmp/writeragent_harper_lint_123.txt",
                            "version": 1,
                            "diagnostics": [
                                {
                                    "code": "PointDiag",
                                    "message": "Insert comma",
                                    "range": {
                                        "start": {"line": 0, "character": 5},
                                        "end": {"line": 0, "character": 5},
                                    },
                                }
                            ],
                        },
                    }
                ).encode("utf-8")
            ),
            _make_lsp_chunk(json.dumps({"jsonrpc": "2.0", "id": 2, "result": []}).encode("utf-8")),
        ]
    )

    with patch("time.time_ns", return_value=123):
        res = _lint_with_locked_client("hello world")

    assert len(res["errors"]) == 1
    err = res["errors"][0]
    assert err["wrong"] == ""
    assert err["n_error_start"] == 5
    assert err["n_error_length"] == 0


@patch("subprocess.Popen")
def test_harper_workspace_configuration_dialect(mock_popen: MagicMock) -> None:
    mock_proc = _mock_harper_lsp_stream(
        [
            _make_lsp_chunk(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}).encode("utf-8")),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "workspace/configuration",
                        "params": {"items": [{"section": "harper-ls"}]},
                    }
                ).encode("utf-8")
            ),
            _make_lsp_chunk(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/publishDiagnostics",
                        "params": {
                            "uri": "file:///tmp/writeragent_harper_lint_123.txt",
                            "version": 1,
                            "diagnostics": [],
                        },
                    }
                ).encode("utf-8")
            ),
        ]
    )
    mock_popen.return_value = mock_proc

    with patch("time.time_ns", return_value=123):
        client = HarperLSClient("/bin/harper-ls", bcp47="en-US")
        client.lint("colour is fine.", bcp47="en-GB")

    written = b"".join(call.args[0] for call in mock_proc.stdin.write.call_args_list if call.args)
    assert b'"dialect": "British"' in written


def test_read_exactly_handles_partial_reads() -> None:
    payload = b"abcdefghij"

    class PartialReader:
        def __init__(self) -> None:
            self._parts = iter([payload[:3], payload[3:7], payload[7:]])

        def read(self, n: int) -> bytes:
            return next(self._parts, b"")

    assert read_exactly(PartialReader(), len(payload)) == payload


def test_read_installed_version_sidecar(tmp_path: Path) -> None:
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    assert _read_installed_version(harper_dir) is None
    (harper_dir / "harper-ls.version").write_text("2.6.0", encoding="utf-8")
    assert _read_installed_version(harper_dir) == "2.6.0"


def _sample_release(version: str = "2.6.0") -> HarperReleaseAsset:
    return HarperReleaseAsset(
        version=version,
        asset_name="harper-ls-x86_64-unknown-linux-gnu.tar.gz",
        download_url=f"https://github.com/Automattic/harper/releases/download/v{version}/harper-ls-x86_64-unknown-linux-gnu.tar.gz",
        sha256="abc123",
    )


def _sample_api_payload(version: str = "2.7.0") -> dict[str, Any]:
    return {
        "tag_name": f"v{version}",
        "assets": [
            {
                "name": "harper-ls-x86_64-unknown-linux-gnu.tar.gz",
                "browser_download_url": "https://example.com/harper.tar.gz",
                "digest": "sha256:abc123",
            }
        ],
    }


def _harper_binary_name() -> str:
    return "harper-ls.exe" if os.name == "nt" else "harper-ls"


@patch("plugin.writer.locale.harper_binary._download_harper_binary")
@patch("plugin.writer.locale.harper_binary._fetch_latest_release_asset")
def test_get_harper_binary_redownloads_when_latest_changes(
    mock_fetch: MagicMock,
    mock_download: MagicMock,
    tmp_path: Path,
) -> None:
    mock_fetch.return_value = _sample_release("2.7.0")
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    binary_path = harper_dir / _harper_binary_name()
    binary_path.write_bytes(b"old")
    (harper_dir / "harper-ls.version").write_text("2.6.0", encoding="utf-8")

    with patch("plugin.writer.locale.harper_binary.shutil.which", return_value=None):
        path = harper_binary_module.get_harper_binary(str(tmp_path))

    mock_download.assert_called_once_with(binary_path, mock_fetch.return_value, heartbeat_fn=None)
    assert path == str(binary_path)


@patch("plugin.writer.locale.harper_binary._download_harper_binary")
@patch("plugin.writer.locale.harper_binary._fetch_latest_release_asset")
def test_get_harper_binary_skips_download_when_up_to_date(
    mock_fetch: MagicMock,
    mock_download: MagicMock,
    tmp_path: Path,
) -> None:
    mock_fetch.return_value = _sample_release("2.6.0")
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    binary_path = harper_dir / _harper_binary_name()
    binary_path.write_bytes(b"current")
    (harper_dir / "harper-ls.version").write_text("2.6.0", encoding="utf-8")

    with patch("plugin.writer.locale.harper_binary.shutil.which", return_value=None):
        path = harper_binary_module.get_harper_binary(str(tmp_path))

    mock_download.assert_not_called()
    assert path == str(binary_path)


@pytest.mark.parametrize(
    "api_patch",
    [
        pytest.param({"side_effect": urllib.error.URLError("offline")}, id="network_error"),
        pytest.param({"return_value": {"tag_name": "v2.7.0", "assets": []}}, id="unusable_api_response"),
    ],
)
def test_get_harper_binary_uses_installed_when_weekly_check_fails(
    tmp_path: Path,
    api_patch: dict[str, Any],
) -> None:
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    binary_path = harper_dir / _harper_binary_name()
    binary_path.write_bytes(b"installed")
    (harper_dir / "harper-ls.version").write_text("2.6.0", encoding="utf-8")
    stale_payload = {
        "checked_at": time.time() - harper_binary_module._RELEASE_CHECK_INTERVAL_SEC - 60,
        "version": "2.6.0",
        "asset_name": "harper-ls-x86_64-unknown-linux-gnu.tar.gz",
        "download_url": "https://example.com/harper.tar.gz",
        "sha256": "abc123",
    }
    cache_path = harper_dir / "harper-ls.release.json"
    cache_path.write_text(json.dumps(stale_payload), encoding="utf-8")

    before = time.time()
    with (
        patch("plugin.writer.locale.harper_binary.shutil.which", return_value=None),
        patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"),
        patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"),
        patch("plugin.writer.locale.harper_binary._github_api_request", **api_patch) as mock_api,
    ):
        path = harper_binary_module.get_harper_binary(str(tmp_path))
    after = time.time()

    mock_api.assert_called_once()
    assert path == str(binary_path)
    # Failed check records last_failed_at without refreshing checked_at or dropping cached fields.
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["checked_at"] == stale_payload["checked_at"]
    assert cached["version"] == stale_payload["version"]
    assert cached["asset_name"] == stale_payload["asset_name"]
    assert cached["download_url"] == stale_payload["download_url"]
    assert cached["sha256"] == stale_payload["sha256"]
    assert isinstance(cached["last_failed_at"], float)
    assert before <= cached["last_failed_at"] <= after


def test_get_harper_binary_skips_network_during_failure_backoff(tmp_path: Path) -> None:
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    binary_path = harper_dir / _harper_binary_name()
    binary_path.write_bytes(b"installed")
    (harper_dir / "harper-ls.version").write_text("2.6.0", encoding="utf-8")

    with (
        patch("plugin.writer.locale.harper_binary.shutil.which", return_value=None),
        patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"),
        patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"),
        patch("plugin.writer.locale.harper_binary._github_api_request", side_effect=urllib.error.URLError("offline")) as mock_api,
    ):
        first_path = harper_binary_module.get_harper_binary(str(tmp_path))
        second_path = harper_binary_module.get_harper_binary(str(tmp_path))

    assert first_path == str(binary_path)
    assert second_path == str(binary_path)
    mock_api.assert_called_once()


def test_get_harper_binary_rechecks_after_failure_backoff_expires(tmp_path: Path) -> None:
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    binary_path = harper_dir / _harper_binary_name()
    binary_path.write_bytes(b"installed")
    (harper_dir / "harper-ls.version").write_text("2.6.0", encoding="utf-8")
    cache_path = harper_dir / "harper-ls.release.json"
    now = [1_700_000_000.0]

    with (
        patch("plugin.writer.locale.harper_binary.time.time", side_effect=lambda: now[0]),
        patch("plugin.writer.locale.harper_binary.shutil.which", return_value=None),
        patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"),
        patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"),
        patch(
            "plugin.writer.locale.harper_binary._github_api_request",
            side_effect=[
                urllib.error.URLError("offline"),
                urllib.error.URLError("still offline"),
                _sample_api_payload("2.6.0"),
            ],
        ) as mock_api,
    ):
        # Start 1: failure records last_failed_at and falls back to installed binary.
        assert harper_binary_module.get_harper_binary(str(tmp_path)) == str(binary_path)
        assert mock_api.call_count == 1
        assert json.loads(cache_path.read_text(encoding="utf-8"))["last_failed_at"] == now[0]

        # Start 2: just before backoff expires, network is still skipped.
        now[0] += harper_binary_module._RELEASE_FAILURE_BACKOFF_SEC - 1
        assert harper_binary_module.get_harper_binary(str(tmp_path)) == str(binary_path)
        assert mock_api.call_count == 1

        # Start 3: once backoff expires, release check runs again; another failure refreshes last_failed_at.
        now[0] += 1
        assert harper_binary_module.get_harper_binary(str(tmp_path)) == str(binary_path)
        assert mock_api.call_count == 2
        assert json.loads(cache_path.read_text(encoding="utf-8"))["last_failed_at"] == now[0]

        # Start 4: a clock rollback leaving last_failed_at in the future does not suppress the check.
        now[0] -= 60
        assert harper_binary_module.get_harper_binary(str(tmp_path)) == str(binary_path)
        assert mock_api.call_count == 3
        updated = json.loads(cache_path.read_text(encoding="utf-8"))
        assert "last_failed_at" not in updated
        assert updated["checked_at"] == now[0]

        # Start 5: normal weekly cache interval remains active after a successful check.
        now[0] += 60
        assert harper_binary_module.get_harper_binary(str(tmp_path)) == str(binary_path)
        assert mock_api.call_count == 3


def test_get_harper_binary_raises_when_weekly_check_fails_and_not_installed(tmp_path: Path) -> None:
    cache_path = tmp_path / "harper" / "harper-ls.release.json"
    with (
        patch("plugin.writer.locale.harper_binary.shutil.which", return_value=None),
        patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"),
        patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"),
        patch("plugin.writer.locale.harper_binary._github_api_request", side_effect=urllib.error.URLError("offline")) as mock_api,
    ):
        with pytest.raises(RuntimeError, match="Harper releases API request failed"):
            harper_binary_module.get_harper_binary(str(tmp_path))
        assert "last_failed_at" in json.loads(cache_path.read_text(encoding="utf-8"))
        # Without an installed binary, a later attempt still retries instead of staying locked out.
        with pytest.raises(RuntimeError, match="Harper releases API request failed"):
            harper_binary_module.get_harper_binary(str(tmp_path))

    assert mock_api.call_count == 2



@pytest.mark.parametrize(
    ("asset_name", "download_url", "processor_attr", "extract_suffix", "dest_name", "payload"),
    [
        pytest.param(
            "harper-ls-x86_64-unknown-linux-gnu.tar.gz",
            "https://example.com/harper.tar.gz",
            "Untar",
            ".untar",
            "harper-ls",
            b"fake-binary",
            id="tar_gz",
        ),
        pytest.param(
            "harper-ls-x86_64-pc-windows-msvc.zip",
            "https://example.com/harper.zip",
            "Unzip",
            ".unzip",
            "harper-ls.exe",
            b"fake-windows-binary",
            id="windows_zip",
        ),
    ],
)
@patch("plugin.writer.locale.harper_binary.retrieve")
def test_download_harper_binary_installs_and_cleans_up(
    mock_retrieve: MagicMock,
    tmp_path: Path,
    asset_name: str,
    download_url: str,
    processor_attr: str,
    extract_suffix: str,
    dest_name: str,
    payload: bytes,
) -> None:
    release = HarperReleaseAsset(
        version="2.6.0",
        asset_name=asset_name,
        download_url=download_url,
        sha256="abc123",
    )
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir(parents=True, exist_ok=True)
    # Dest name matches platform install layout; avoid patching os.name (WindowsPath).
    dest = harper_dir / dest_name
    captured: dict[str, Path] = {}

    def fake_retrieve(*, path: str, fname: str, processor=None, **kwargs) -> str:
        del kwargs
        assert processor is None
        download_dir = Path(path)
        archive_path = download_dir / fname
        archive_path.write_bytes(b"fake-archive")
        extracted = download_dir / f"{fname}{extract_suffix}" / dest_name
        extracted.parent.mkdir(parents=True)
        extracted.write_bytes(payload)
        captured["download_dir"] = download_dir
        captured["archive_path"] = archive_path
        captured["extracted"] = extracted
        return str(archive_path)

    mock_retrieve.side_effect = fake_retrieve

    def fake_processor(fname: str, action: str, pup) -> list[str]:
        del fname, action, pup
        return [str(captured["extracted"])]

    with patch(f"plugin.writer.locale.harper_binary.{processor_attr}", return_value=fake_processor):
        harper_binary_module._download_harper_binary(dest, release)

    mock_retrieve.assert_called_once()
    assert dest.read_bytes() == payload
    assert (harper_dir / "harper-ls.version").read_text(encoding="utf-8") == "2.6.0"
    assert not (harper_dir / f"{release.asset_name}{extract_suffix}").exists()
    assert not captured["download_dir"].exists()
    assert captured["download_dir"] != harper_dir
    assert not captured["archive_path"].exists()
    assert not (harper_dir / release.asset_name).exists()
    assert {p.name for p in harper_dir.iterdir()} == {dest_name, "harper-ls.version"}


@patch("plugin.writer.locale.harper_binary.retrieve")
def test_download_harper_binary_propagates_retrieve_failure(mock_retrieve: MagicMock, tmp_path: Path) -> None:
    release = HarperReleaseAsset(
        version="2.6.0",
        asset_name="harper-ls-x86_64-unknown-linux-gnu.tar.gz",
        download_url="https://example.com/harper.tar.gz",
        sha256="deadbeef",
    )
    mock_retrieve.side_effect = ValueError("SHA256 hash of downloaded file does not match")

    dest = tmp_path / "harper" / "harper-ls"
    harper_dir = dest.parent
    harper_dir.mkdir(parents=True, exist_ok=True)

    with pytest.raises(RuntimeError, match="Failed to auto-download Harper binary"):
        harper_binary_module._download_harper_binary(dest, release)

    assert not (harper_dir / release.asset_name).exists()


def test_fetch_latest_release_asset_uses_github_api(tmp_path: Path) -> None:
    with patch("plugin.writer.locale.harper_binary._github_api_request", return_value=_sample_api_payload("2.7.0")), \
         patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"), \
         patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"):
        release = _fetch_latest_release_asset(tmp_path / "harper")

    assert release.version == "2.7.0"
    assert release.sha256 == "abc123"


@patch("plugin.writer.locale.harper_binary._download_harper_binary")
@patch("plugin.writer.locale.harper_binary._fetch_latest_release_asset")
def test_get_harper_binary_emits_heartbeat_progress(
    mock_fetch: MagicMock,
    mock_download: MagicMock,
    tmp_path: Path,
) -> None:
    mock_fetch.return_value = _sample_release("2.6.0")
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    binary_path = harper_dir / _harper_binary_name()
    binary_path.write_bytes(b"current")
    (harper_dir / "harper-ls.version").write_text("2.6.0", encoding="utf-8")
    messages: list[str] = []
    msgids: list[str] = []

    def heartbeat_fn(payload: dict[str, str]) -> None:
        messages.append(str(payload.get("message") or ""))

    def fake_translate(text: str) -> str:
        msgids.append(text)
        return f"TR:{text}"

    with (
        patch.object(harper_binary_module, "_", side_effect=fake_translate),
        patch("plugin.writer.locale.harper_binary.shutil.which", return_value=None),
    ):
        harper_binary_module.get_harper_binary(str(tmp_path), heartbeat_fn=heartbeat_fn)

    assert msgids == ["Resolving harper-ls binary…", "Using installed harper-ls v{version}"]
    assert messages == ["TR:Resolving harper-ls binary…", "TR:Using installed harper-ls v2.6.0"]
    mock_download.assert_not_called()


def test_harper_binary_progress_messages_are_translated(tmp_path: Path) -> None:
    messages: list[str] = []
    msgids: list[str] = []

    def heartbeat_fn(payload: dict[str, str]) -> None:
        messages.append(str(payload.get("message") or ""))

    def fake_translate(text: str) -> str:
        msgids.append(text)
        return f"TR:{text}"

    with (
        patch.object(harper_binary_module, "_", side_effect=fake_translate),
        patch("plugin.writer.locale.harper_binary.shutil.which", return_value="/usr/bin/harper-ls"),
    ):
        harper_binary_module.get_harper_binary(str(tmp_path), heartbeat_fn=heartbeat_fn)

    assert msgids == ["Resolving harper-ls binary…", "Using system harper-ls"]
    assert messages == ["TR:Resolving harper-ls binary…", "TR:Using system harper-ls"]

    messages.clear()
    msgids.clear()
    with (
        patch.object(harper_binary_module, "_", side_effect=fake_translate),
        patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"),
        patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"),
        patch("plugin.writer.locale.harper_binary._github_api_request", return_value=_sample_api_payload("2.6.0")),
    ):
        _fetch_latest_release_asset(tmp_path / "harper", heartbeat_fn=heartbeat_fn)

    assert msgids == ["Checking Harper release…"]
    assert messages == ["TR:Checking Harper release…"]

    messages.clear()
    msgids.clear()
    dest = tmp_path / "dl" / _harper_binary_name()
    release = _sample_release("2.7.0")

    def fake_retrieve(**kwargs: Any) -> str:
        archive = Path(kwargs["path"]) / kwargs["fname"]
        archive.write_bytes(b"archive")
        return str(archive)

    def fake_untar(extract_dir: str) -> Any:
        def _run(_archive: str, _action: str, _pooch: Any) -> list[str]:
            member = Path(extract_dir) / _harper_binary_name()
            member.parent.mkdir(parents=True, exist_ok=True)
            member.write_bytes(b"bin")
            return [str(member)]

        return _run

    with (
        patch.object(harper_binary_module, "_", side_effect=fake_translate),
        patch("plugin.writer.locale.harper_binary.retrieve", side_effect=fake_retrieve),
        patch("plugin.writer.locale.harper_binary.Untar", side_effect=fake_untar),
    ):
        harper_binary_module._download_harper_binary(dest, release, heartbeat_fn=heartbeat_fn)

    assert msgids == ["Downloading harper-ls v{version}…", "Extracting harper-ls…"]
    assert messages == [
        "TR:Downloading harper-ls v2.7.0…",
        "TR:Extracting harper-ls…",
    ]


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        json.dumps({"asset_name": "harper-ls-x86_64-unknown-linux-gnu.tar.gz", "checked_at": "soon", "version": "9.9.9", "download_url": "https://x", "sha256": ""}),
        json.dumps({"asset_name": "harper-ls-x86_64-unknown-linux-gnu.tar.gz", "checked_at": 1e18, "version": 9, "download_url": "https://x", "sha256": ""}),
        json.dumps({"asset_name": "harper-ls-x86_64-unknown-linux-gnu.tar.gz", "checked_at": 1e18, "version": "9.9.9", "sha256": ""}),
    ],
)
def test_read_persisted_release_malformed_json_is_cache_miss(tmp_path: Path, payload: str) -> None:
    harper_dir = tmp_path / "harper"
    harper_dir.mkdir()
    (harper_dir / "harper-ls.release.json").write_text(payload, encoding="utf-8")

    assert harper_binary_module._read_persisted_release(harper_dir, "harper-ls-x86_64-unknown-linux-gnu.tar.gz") is None


def test_fetch_latest_release_asset_raises_when_asset_missing(tmp_path: Path) -> None:
    api_payload = {"tag_name": "v2.7.0", "assets": []}

    with patch("plugin.writer.locale.harper_binary._github_api_request", return_value=api_payload), \
         patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"), \
         patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"):
        with pytest.raises(RuntimeError, match="not found in latest release"):
            _fetch_latest_release_asset(tmp_path / "harper")


def test_fetch_latest_release_asset_raises_on_github_api_failure(tmp_path: Path) -> None:
    with patch("plugin.writer.locale.harper_binary._github_api_request", side_effect=OSError("network down")), \
         patch("plugin.writer.locale.harper_binary.platform.system", return_value="Linux"), \
         patch("plugin.writer.locale.harper_binary.platform.machine", return_value="x86_64"):
        with pytest.raises(RuntimeError, match="Harper releases API request failed"):
            _fetch_latest_release_asset(tmp_path / "harper")


def test_harper_lsp_initialize_raises_on_popen_failure() -> None:
    with patch("subprocess.Popen", side_effect=OSError("exec failed")):
        with pytest.raises(RuntimeError, match=r"^Failed to start/initialize harper-ls: exec failed$"):
            HarperLSClient("/bin/harper-ls", bcp47="en-US")


def test_normalize_spaces_1to1() -> None:
    from plugin.writer.locale.harper import normalize_spaces_1to1

    assert normalize_spaces_1to1("") == ""
    assert normalize_spaces_1to1("Hello world") == "Hello world"
    # NBSP, CJK ideographic space, typography thin space
    text_with_spaces = "Hello\xa0world\u3000test\u2009sentence\nNew\r\nline"
    normalized = normalize_spaces_1to1(text_with_spaces)
    assert normalized == "Hello world test sentence\nNew\r\nline"
    assert len(normalized) == len(text_with_spaces)



def test_harper_try_lint_idle_kicks_one_ensure(ensure_jobs: list[str]) -> None:
    assert harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == ["harper-ensure-ready"]
    assert harper_module.runtime.state is HarperRuntimeState.RESOLVING
    assert harper_try_lint("Hello again.", "/tmp", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == ["harper-ensure-ready"]


def test_harper_try_lint_ready_returns_errors(ensure_jobs: list[str]) -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    mock_client.lint.return_value = [
        {
            "diagnostic": {
                "message": "Start with capital letter",
                "code": "SentenceCapitalization",
                "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
            },
            "suggestions": ["This"],
        }
    ]
    _ready_runtime(mock_client)

    res = harper_try_lint("this is text", "/tmp", bcp47="en-US", ctx=object())
    assert res is not None
    assert res["errors"][0]["wrong"] == "this"
    assert res["errors"][0]["correct"] == "This"
    assert ensure_jobs == []


def test_harper_try_lint_dead_process_kicks_ensure(ensure_jobs: list[str]) -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    _ready_runtime(mock_client)
    mock_client.is_alive.return_value = False

    assert harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == ["harper-ensure-ready"]
    assert harper_module.runtime.state is HarperRuntimeState.RESOLVING


def test_harper_try_lint_failed_cooldown_skips_retry(ensure_jobs: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _failed_runtime(monkeypatch, cooled_down=False)
    assert harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == []


def test_harper_try_lint_failed_after_cooldown_retries(ensure_jobs: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _failed_runtime(monkeypatch, cooled_down=True)
    assert harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == ["harper-ensure-ready"]
    assert harper_module.runtime.state is HarperRuntimeState.RESOLVING


def test_harper_try_lint_eof_returns_none(ensure_jobs: list[str]) -> None:
    """EOF during lint is not a clean sentence, so the caller must not cache it."""
    client = _bare_harper_client()
    client.stdout_queue.put(None)
    _ready_runtime(client)
    with patch.object(client, "_write", lambda _payload: None):
        assert harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == ["harper-ensure-ready"]
    assert harper_module.runtime.state is HarperRuntimeState.RESOLVING


def test_ensure_replaces_dead_cached_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ensure after cooldown must not raise on the same dead client."""
    dead = MagicMock()
    dead.is_alive.return_value = True
    dead.binary_path = "/bin/harper-ls"
    dead.user_config_dir = "/tmp/cfg"
    _ready_runtime(dead)
    dead.is_alive.return_value = False
    _failed_runtime(monkeypatch, cooled_down=True)
    fresh = MagicMock()
    fresh.is_alive.return_value = True
    held: list[bool] = []

    def _build(*_args: object, **_kwargs: object) -> MagicMock:
        held.append(harper_module.runtime.lock.locked())
        return fresh

    with (
        patch("plugin.writer.locale.harper.get_harper_binary", return_value="/bin/harper-ls"),
        patch("plugin.writer.locale.harper.HarperLSClient", side_effect=_build),
        patch("plugin.writer.locale.harper._schedule_proofread_again") as mock_sched,
    ):
        harper_module.runtime.ensure_body("/tmp/cfg", "en-US")

    dead.close.assert_called_once()
    assert held == [False]
    assert harper_module.runtime.clients["/bin/harper-ls"] is fresh
    assert harper_module.runtime.state is HarperRuntimeState.READY
    mock_sched.assert_called_once()
    assert not harper_module.runtime.lock.locked()


def test_ensure_missing_binary_still_fails_and_cools_down(ensure_jobs: list[str]) -> None:
    mock_status = MagicMock()
    with (
        patch("plugin.writer.locale.harper.get_harper_binary", side_effect=OSError("harper-ls missing")),
        patch("plugin.writer.locale.harper.get_grammar_status", return_value=mock_status),
    ):
        harper_module.runtime.ensure_body("/tmp/cfg", "en-US")
    assert harper_module.runtime.state is HarperRuntimeState.FAILED
    assert harper_module.runtime.clients == {}
    mock_status.start_failed.assert_called_once()
    assert harper_try_lint("Hello.", "/tmp/cfg", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == []


def test_ensure_failed_restart_drops_dead_client() -> None:
    """A restart that cannot start must not leave the dead client cached."""
    dead = MagicMock()
    dead.is_alive.return_value = True
    dead.binary_path = "/bin/harper-ls"
    dead.user_config_dir = "/tmp/cfg"
    _ready_runtime(dead)
    dead.is_alive.return_value = False

    with (
        patch("plugin.writer.locale.harper.get_harper_binary", return_value="/bin/harper-ls"),
        patch("plugin.writer.locale.harper.HarperLSClient", side_effect=OSError("binary missing")),
        patch("plugin.writer.locale.harper._schedule_proofread_again") as mock_sched,
    ):
        harper_module.runtime.ensure_body("/tmp/cfg", "en-US")
    dead.close.assert_called_once()
    assert harper_module.runtime.clients == {}
    assert harper_module.runtime.state is HarperRuntimeState.FAILED
    mock_sched.assert_not_called()
    assert not harper_module.runtime.lock.locked()

    fresh = MagicMock()
    fresh.is_alive.return_value = True
    with (
        patch("plugin.writer.locale.harper.get_harper_binary", return_value="/bin/harper-ls"),
        patch("plugin.writer.locale.harper.HarperLSClient", return_value=fresh),
        patch("plugin.writer.locale.harper._schedule_proofread_again"),
    ):
        harper_module.runtime.ensure_body("/tmp/cfg", "en-US")
    assert dead.close.call_count == 1
    assert harper_module.runtime.clients["/bin/harper-ls"] is fresh
    assert harper_module.runtime.state is HarperRuntimeState.READY


@pytest.mark.parametrize(
    "is_libreharper, provider, expected_submitted, expected_state",
    [
        pytest.param(True, None, True, HarperRuntimeState.RESOLVING, id="libreharper_submits_job"),
        pytest.param(False, "harper", True, HarperRuntimeState.RESOLVING, id="writeragent_harper_submits_job"),
        pytest.param(False, "off", False, HarperRuntimeState.IDLE, id="writeragent_off_skips"),
        pytest.param(False, "llm", False, HarperRuntimeState.IDLE, id="writeragent_llm_skips"),
    ],
)
@patch("plugin.framework.worker_pool.run_in_background")
def test_maybe_start_harper_async(
    mock_bg: MagicMock,
    is_libreharper: bool,
    provider: str | None,
    expected_submitted: bool,
    expected_state: HarperRuntimeState,
) -> None:
    with patch("plugin.framework.uno_context.is_libreharper", return_value=is_libreharper):
        if provider is None:
            submitted = maybe_start_harper_async("/tmp")
        else:
            with patch("plugin.writer.locale.grammar_settings.provider", return_value=provider):
                submitted = maybe_start_harper_async("/tmp")
        assert submitted is expected_submitted
        assert mock_bg.call_count == (1 if expected_submitted else 0)
        assert harper_module.runtime.state is expected_state


@patch("plugin.framework.worker_pool.run_in_background")
def test_maybe_start_harper_async_idempotent_when_resolving(mock_bg: MagicMock) -> None:
    _resolving_runtime()
    with patch("plugin.framework.uno_context.is_libreharper", return_value=True):
        submitted = maybe_start_harper_async("/tmp")
        assert submitted is False
        mock_bg.assert_not_called()
        assert harper_module.runtime.state is HarperRuntimeState.RESOLVING


@patch("plugin.framework.worker_pool.run_in_background")
def test_maybe_start_harper_async_skips_empty_config_dir(mock_bg: MagicMock) -> None:
    with (
        patch("plugin.framework.uno_context.is_libreharper", return_value=True),
        patch("plugin.framework.config.user_config_dir", return_value=""),
    ):
        submitted = maybe_start_harper_async("")
        assert submitted is False
        mock_bg.assert_not_called()
        assert harper_module.runtime.state is HarperRuntimeState.IDLE


@patch("plugin.framework.worker_pool.run_in_background")
def test_harper_ensure_ready_async_submit_failure_resets_idle(mock_bg: MagicMock) -> None:
    mock_bg.side_effect = RuntimeError("pool not ready")
    submitted = harper_module.harper_ensure_ready_async("/tmp", "en-US")
    assert submitted is False
    assert harper_module.runtime.state is HarperRuntimeState.IDLE


def test_harper_ensure_ready_body_schedules_proofread_again() -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    with (
        patch("plugin.writer.locale.harper.get_harper_binary", return_value="/bin/harper-ls"),
        patch.object(harper_module.runtime, "install_client", return_value=mock_client),
        patch("plugin.writer.locale.harper._schedule_proofread_again") as mock_sched,
    ):
        harper_module.runtime.ensure_body("/tmp", "en-US")
    mock_sched.assert_called_once()
    assert harper_module.runtime.state is HarperRuntimeState.READY


def test_harper_runtime_is_ready_requires_alive_client() -> None:
    assert harper_module.runtime.is_ready() is False
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    _ready_runtime(mock_client)
    assert harper_module.runtime.is_ready() is True
    mock_client.is_alive.return_value = False
    assert harper_module.runtime.is_ready() is False


def test_harper_runtime_mark_idle_clears_ready_state() -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    _ready_runtime(mock_client)
    assert harper_module.runtime.is_ready() is True
    harper_module.runtime.mark_idle()
    assert harper_module.runtime.state is HarperRuntimeState.IDLE


def test_harper_try_lint_waits_for_lint_lock_and_pumps() -> None:
    """A held lock blocks harper_try_lint (pumping via wait_while_pumping) until released."""
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    mock_client.lint.return_value = []
    _ready_runtime(mock_client)

    harper_module.runtime.lock.acquire()
    released = threading.Event()
    try:
        def _gated_release() -> None:
            released.wait(2.0)
            if harper_module.runtime.lock.locked():
                try:
                    harper_module.runtime.lock.release()
                except RuntimeError:
                    pass

        from plugin.framework.worker_pool import run_in_background
        handle = run_in_background(_gated_release, name="test-gated-release", dedicated=True)

        def fake_wait(done: threading.Event, ctx: object, *, timeout: float) -> bool:
            del ctx
            released.set()
            return done.wait(timeout)

        with patch("plugin.framework.vcl_pumping.wait_while_pumping", fake_wait):
            res = harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=object())
        handle.join(timeout=1.0)
        assert res == {"errors": []}
    finally:
        released.set()
        if harper_module.runtime.lock.locked():
            try:
                harper_module.runtime.lock.release()
            except RuntimeError:
                pass


def test_harper_lock_wait_times_out_without_holding_lock(ensure_jobs: list[str]) -> None:
    harper_module.runtime.lock.acquire()
    try:
        # Pytest counts as the main thread, so _DIALOG_LINT_BUDGET_SEC applies.
        with patch("plugin.writer.locale.harper._LINT_BUDGET_SEC", 0.05), \
             patch("plugin.writer.locale.harper._DIALOG_LINT_BUDGET_SEC", 0.05):
            assert harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=object()) is None
            assert ensure_jobs == []
    finally:
        harper_module.runtime.lock.release()
    assert not harper_module.runtime.lock.locked()
    assert harper_module.runtime.lock.acquire(timeout=0.05) is True
    harper_module.runtime.lock.release()


def test_main_thread_state_lock_does_not_wait_out_a_held_runtime_lock() -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    _ready_runtime(mock_client)

    held = threading.Event()
    release = threading.Event()

    def _hold_lock() -> None:
        harper_module.runtime.lock.acquire()
        try:
            held.set()
            release.wait()
        finally:
            harper_module.runtime.lock.release()

    holder = threading.Thread(target=_hold_lock, name="test-state-lock-holder")
    holder.start()
    assert held.wait(timeout=1.0) is True

    mock_bg = MagicMock()

    def fake_run_in_background(target: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "harper-lint-wait":
            target(*args)
            return MagicMock()
        return mock_bg(target, *args, **kwargs)

    try:
        with (
            patch("plugin.framework.queue_executor.main.is_current", return_value=True),
            patch.object(harper_module.runtime, "lint_now", side_effect=RuntimeError("simulated lint error")),
            patch("plugin.framework.worker_pool.run_in_background", side_effect=fake_run_in_background),
        ):
            res = harper_try_lint("Hi.", "/tmp", bcp47="en-US", ctx=object())
            assert res is None
            mock_bg.assert_not_called()
            assert harper_module.runtime.state is HarperRuntimeState.READY
            assert harper_module.runtime.is_ready() is False
            harper_module.runtime.start_failed()
            harper_module.runtime.note_start_failure_shown()
            harper_module.runtime.show_start_failure_once()
            assert not release.is_set()
            assert holder.is_alive()
    finally:
        release.set()
        holder.join(timeout=2.0)

    assert harper_module.runtime.is_ready() is True


def test_ensure_ready_empty_listeners_recovers_on_first_attach() -> None:
    """READY + PROOFREAD_AGAIN with no listeners must still re-walk once a listener hooks."""
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader

    ctx = MagicMock()
    with (
        patch("plugin.framework.logging.init_logging"),
        patch("plugin.writer.locale.grammar_persistence.grammar_registry.register_live_proofreader"),
    ):
        pr = WriterAgentAiGrammarProofreader(ctx)
    from plugin.writer.locale.grammar_settings import GrammarProfile

    pr._profile = GrammarProfile("harper", "harper", False)
    from plugin.writer.locale.grammar_persistence import grammar_registry

    grammar_registry.register_live_proofreader(pr)
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    listener = MagicMock()
    try:
        with (
            patch("plugin.writer.locale.harper.get_harper_binary", return_value="/bin/harper-ls"),
            patch.object(harper_module.runtime, "install_client", return_value=mock_client),
            patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *a, **k: fn(*a, **k)),
            patch("plugin.writer.locale.harper.get_grammar_status"),
        ):
            harper_module.runtime.ensure_body("/tmp", "en-US")
            assert pr._pending_proofread_again is True
            listener.processLinguServiceEvent.assert_not_called()
            pr.addLinguServiceEventListener(listener)
        listener.processLinguServiceEvent.assert_called_once()
        assert listener.processLinguServiceEvent.call_args[0][0].nEvent == int(
            harper_module.uno.getConstantByName("com.sun.star.linguistic2.LinguServiceEventFlags.PROOFREAD_AGAIN")
        ) if hasattr(harper_module, "uno") else 1
    finally:
        grammar_registry.live_proofreaders.discard(pr)

def test_harper_try_lint_empty_config_dir_does_not_ensure(ensure_jobs: list[str]) -> None:
    assert harper_try_lint("Hello.", "", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == []
    assert harper_module.runtime.state is HarperRuntimeState.IDLE


def test_harper_try_lint_returns_none_and_kicks_ensure_on_lint_exception(ensure_jobs: list[str]) -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    mock_client.lint.side_effect = RuntimeError("broken pipe")
    _ready_runtime(mock_client)

    assert harper_try_lint("He go to the store.", "/tmp", bcp47="en-US", ctx=object()) is None
    assert ensure_jobs == ["harper-ensure-ready"]


def test_harper_try_lint_gives_up_on_sentence_after_three_failures(ensure_jobs: list[str]) -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    mock_client.lint.side_effect = RuntimeError("harper crashed")
    _ready_runtime(mock_client)

    bad = "Bad sentence that crashes harper."
    other = "Another sentence."
    assert harper_try_lint(bad, "/tmp", bcp47="en-US", ctx=object()) is None
    _ready_runtime(mock_client)
    assert harper_try_lint(bad, "/tmp", bcp47="en-US", ctx=object()) is None
    _ready_runtime(mock_client)
    assert harper_try_lint(bad, "/tmp", bcp47="en-US", ctx=object()) == {"errors": [], "gave_up": True}
    _ready_runtime(mock_client)
    assert harper_try_lint(other, "/tmp", bcp47="en-US", ctx=object()) is None
    assert len(ensure_jobs) == 4


def test_harper_try_lint_last_stalled_code_action_keeps_errors(ensure_jobs: list[str]) -> None:
    """After two stalled suggestion fetches, the last try gives up and keeps the underline."""
    sentence = "this is text."
    results: list[dict[str, Any] | None] = []
    for _ in range(3):
        client = _bare_harper_client()
        _publish_one_diagnostic(client)
        client.stdout_queue.put(None)
        with patch.object(client, "_write", lambda _payload: None):
            _ready_runtime(client)
            results.append(harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()))
    assert results[0] is None
    assert results[1] is None
    last = results[2]
    assert last is not None
    assert last.get("gave_up") is True
    errors = last["errors"]
    assert len(errors) == 1
    assert errors[0]["wrong"] == "this"
    assert errors[0]["suggestions"] == []
    assert errors[0]["correct"] == ""
    assert ensure_jobs == ["harper-ensure-ready"] * 3


def test_harper_try_lint_final_failure_before_diagnostics_keeps_prior_errors(ensure_jobs: list[str]) -> None:
    """When tries 1 and 2 stall at suggestions and try 3 fails before diagnostics, keep the latest published errors."""
    sentence = "this is text."
    results: list[dict[str, Any] | None] = []
    for attempt in range(3):
        client = _bare_harper_client()
        if attempt < 2:
            _publish_one_diagnostic(client)
        client.stdout_queue.put(None)
        with patch.object(client, "_write", lambda _payload: None):
            _ready_runtime(client)
            results.append(harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()))
    assert results[0] is None
    assert results[1] is None
    last = results[2]
    assert last is not None
    assert last.get("gave_up") is True
    errors = last["errors"]
    assert len(errors) == 1
    assert errors[0]["wrong"] == "this"
    assert errors[0]["suggestions"] == []
    assert errors[0]["correct"] == ""
    assert harper_module.runtime.failed_results == {}
    assert ensure_jobs == ["harper-ensure-ready"] * 3


def test_harper_try_lint_success_clears_failed_results(ensure_jobs: list[str]) -> None:
    """A successful lint discards prior failed-retry diagnostics so later pre-diagnostic failures give up empty."""
    sentence = "this is text."
    client = _bare_harper_client()
    _publish_one_diagnostic(client)
    client.stdout_queue.put(None)
    with patch.object(client, "_write", lambda _payload: None):
        _ready_runtime(client)
        assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) is None
    assert sentence in harper_module.runtime.failed_results

    next_client = MagicMock()
    next_client.is_alive.return_value = True
    next_client.lint.side_effect = [
        [],
        RuntimeError("harper crashed"),
        RuntimeError("harper crashed"),
        RuntimeError("harper crashed"),
    ]
    _ready_runtime(next_client)
    assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) == {"errors": []}
    assert harper_module.runtime.failed_results == {}

    for _ in range(2):
        _ready_runtime(next_client)
        assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) is None
    _ready_runtime(next_client)
    assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) == {"errors": [], "gave_up": True}
    assert ensure_jobs == ["harper-ensure-ready"] * 4


def test_harper_try_lint_success_resets_failed_lint_count(ensure_jobs: list[str]) -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    mock_client.lint.side_effect = [
        RuntimeError("harper crashed"),
        RuntimeError("harper crashed"),
        [],
        RuntimeError("harper crashed"),
    ]
    sentence = "Flaky sentence."
    _ready_runtime(mock_client)
    assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) is None
    _ready_runtime(mock_client)
    assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) is None
    _ready_runtime(mock_client)
    assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) == {"errors": []}
    assert harper_try_lint(sentence, "/tmp", bcp47="en-US", ctx=object()) is None
    assert len(ensure_jobs) == 3


def test_harper_lock_timeout_does_not_count_as_failed_lint(ensure_jobs: list[str]) -> None:
    harper_module.runtime.lock.acquire()
    try:
        with patch("plugin.writer.locale.harper._LINT_BUDGET_SEC", 0.05), \
             patch("plugin.writer.locale.harper._DIALOG_LINT_BUDGET_SEC", 0.05):
            for _ in range(3):
                assert harper_try_lint("Never reached harper.", "/tmp", bcp47="en-US", ctx=object()) is None
    finally:
        harper_module.runtime.lock.release()
    assert ensure_jobs == []
    assert harper_module.runtime.failed_lints == {}


def _publish_one_diagnostic(client: HarperLSClient) -> None:
    client.stdout_queue.put(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {
                "uri": client.uri,
                "version": 1,
                "diagnostics": [
                    {
                        "code": "SentenceCapitalization",
                        "message": "Start with capital letter",
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}},
                    }
                ],
            },
        }
    )


def test_lint_eof_after_publish_diagnostics_raises() -> None:
    """EOF during codeAction raises HarperSuggestionsError carrying the published diagnostic."""
    client = _bare_harper_client()
    _publish_one_diagnostic(client)
    client.stdout_queue.put(None)
    with patch.object(client, "_write", lambda _payload: None), pytest.raises(HarperSuggestionsError) as raised:
        client.lint("this is text.", bcp47="en-US")
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert "closed before textDocument/codeAction response" in str(raised.value.__cause__)
    assert len(raised.value.results) == 1
    assert raised.value.results[0]["diagnostic"]["code"] == "SentenceCapitalization"
    assert client.proc is None


def test_lint_code_action_timeout_raises() -> None:
    """Timeout during codeAction raises HarperSuggestionsError carrying the published diagnostic."""
    client = _bare_harper_client()
    _publish_one_diagnostic(client)
    sent: list[str] = []
    with patch.object(client, "_write", lambda payload: sent.append(payload["method"])), pytest.raises(HarperSuggestionsError) as raised:
        client.lint("this is text.", bcp47="en-US", deadline=time.monotonic() + 0.5)
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert "textDocument/codeAction" in sent
    assert len(raised.value.results) == 1
    assert raised.value.results[0]["diagnostic"]["code"] == "SentenceCapitalization"
    assert client.proc is None


def test_lint_second_code_action_failure_keeps_first_suggestion() -> None:
    """A later codeAction stall keeps suggestions that already arrived on earlier diagnostics."""
    client = _bare_harper_client()
    client.stdout_queue.put(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {
                "uri": client.uri,
                "version": 1,
                "diagnostics": [
                    {
                        "code": "One",
                        "message": "first",
                        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
                    },
                    {
                        "code": "Two",
                        "message": "second",
                        "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}},
                    },
                ],
            },
        }
    )
    client.stdout_queue.put(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": [
                {
                    "kind": "quickfix",
                    "edit": {"changes": {client.uri: [{"newText": "FIX"}]}},
                }
            ],
        }
    )
    client.stdout_queue.put(None)
    with patch.object(client, "_write", lambda _payload: None), pytest.raises(HarperSuggestionsError) as raised:
        client.lint("one two.", bcp47="en-US")
    results = raised.value.results
    assert len(results) == 2
    assert results[0]["suggestions"] == ["FIX"]
    assert results[1]["suggestions"] == []
    assert client.proc is None


def _ready_harper_client(lint_side_effect: object) -> MagicMock:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    mock_client.lint.side_effect = lint_side_effect
    _ready_runtime(mock_client)
    return mock_client


def test_harper_try_lint_pumps_events_while_lint_outstanding() -> None:
    """Linguistic wait loop must PE2I while a slow lint is still on the worker."""
    lint_started = threading.Event()
    release_lint = threading.Event()

    def _slow_lint(*_a: object, **_k: object) -> list:
        lint_started.set()
        release_lint.wait(timeout=2.0)
        return []

    _ready_harper_client(_slow_lint)
    pumps: list[bool] = []

    def _pe2i(_ctx: object, rounds: int = 1, force: bool = False) -> bool:
        pumps.append(force)
        if lint_started.is_set():
            release_lint.set()
        return True

    ctx = MagicMock()
    with patch("plugin.framework.vcl_pumping.process_events_to_idle", side_effect=_pe2i):
        res = harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=ctx)

    assert res == {"errors": []}
    assert pumps
    assert all(force is False for force in pumps)


def test_harper_try_lint_linguistic_thread_only_waits() -> None:
    """doProofreading is Dummy-*: the wait for a slow lint must not send PE2I to the main thread."""

    def _slow_lint(*_a: object, **_k: object) -> list:
        time.sleep(0.2)
        return []

    _ready_harper_client(_slow_lint)
    box: dict[str, object] = {}

    def _run() -> None:
        with (
            patch("plugin.framework.vcl_pumping.process_events_to_idle") as pe2i,
            patch("plugin.framework.queue_executor.main.post") as post,
        ):
            box["res"] = harper_try_lint("Hello.", "/tmp", bcp47="en-US", ctx=MagicMock())
            box["calls"] = pe2i.call_count + post.call_count

    worker = threading.Thread(target=_run, name="Dummy-21")
    worker.start()
    worker.join(timeout=3.0)
    assert not worker.is_alive()
    assert box == {"res": {"errors": []}, "calls": 0}


def test_harper_try_lint_concurrent_threads_all_return_results() -> None:
    """Other threads' pumped waits must not trip the re-entry assert: they block on the lock."""

    def _slow_lint(*_a: object, **_k: object) -> list:
        time.sleep(0.01)
        return []

    _ready_harper_client(_slow_lint)
    results: list[object] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def _wait(done: threading.Event, _ctx: object, timeout: float | None = None) -> None:
        done.wait(timeout)

    def _run() -> None:
        for _ in range(5):
            try:
                res = harper_try_lint("The the cat.", "/tmp", bcp47="en-US", ctx=MagicMock())
            except BaseException as exc:  # noqa: BLE001 - surfaced via errors list
                with results_lock:
                    errors.append(exc)
                continue
            with results_lock:
                results.append(res)

    with patch("plugin.framework.vcl_pumping.wait_while_pumping", side_effect=_wait):
        threads = [threading.Thread(target=_run, name=f"Dummy-{i}") for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
    assert all(not t.is_alive() for t in threads)
    assert errors == []
    assert results == [{"errors": []}] * 40


def test_harper_close_does_not_block_on_stuck_stdin() -> None:
    """Fixture teardown must not hang if harper-ls stops reading stdin (Windows CI)."""

    client = HarperLSClient.__new__(HarperLSClient)
    client.uri = "file:///tmp/unused.txt"
    client._doc_opened = True
    client.stdout_thread = None
    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    mock_proc.stdin.write.side_effect = lambda *_a, **_k: time.sleep(30)
    mock_proc.stdout = MagicMock()
    client.proc = mock_proc

    started = time.monotonic()
    client.close()
    assert time.monotonic() - started < 2.0
    mock_proc.stdin.write.assert_not_called()
    mock_proc.stdin.close.assert_called()
    mock_proc.terminate.assert_called()
    assert client.proc is None


def test_shutdown_harper_runtime_closes_cached_clients() -> None:
    mock_client = MagicMock()
    mock_client.is_alive.return_value = True
    _ready_runtime(mock_client)
    shutdown_harper_runtime()
    mock_client.close.assert_called_once()
    assert harper_module.runtime.clients == {}
    assert harper_module.runtime.state is HarperRuntimeState.IDLE


def test_reader_sentinel_stays_on_captured_queue() -> None:
    """A superseded stdout reader must not put EOF onto the replacement queue."""
    client = HarperLSClient.__new__(HarperLSClient)
    client.proc = MagicMock()
    client.proc.stdout = BytesIO(b"")
    captured: queue.Queue[dict | None] = queue.Queue()
    replacement: queue.Queue[dict | None] = queue.Queue()
    client.stdout_queue = replacement
    client._read_loop(captured, cast("Any", client.proc).stdout)
    assert captured.get_nowait() is None
    assert replacement.empty()


def test_reader_crash_sentinel_is_not_a_clean_sentence() -> None:
    """A crashed reader still fences its sentinel, and that sentinel is not a publish."""
    client = _bare_harper_client()
    cast("Any", client.proc).stdout = BytesIO(b"")
    captured: queue.Queue[dict | None] = queue.Queue()
    replacement: queue.Queue[dict | None] = queue.Queue()
    client.stdout_queue = replacement
    with patch("plugin.writer.locale.harper.json_rpc_framing.read_frame", side_effect=OSError("reader crashed")):
        client._read_loop(captured, cast("Any", client.proc).stdout)
    assert captured.qsize() == 1
    assert replacement.empty()
    client.stdout_queue = captured
    with pytest.raises(RuntimeError, match="closed before publishDiagnostics"):
        client._collect_diagnostics(1, time.monotonic() + 1)


def test_initialize_joins_old_reader_before_new_queue() -> None:
    """Queue swap happens after the previous reader is fenced."""
    client = HarperLSClient.__new__(HarperLSClient)
    client.binary_path = "/bin/harper-ls"
    client.heartbeat_fn = None
    client._doc_version = 3
    client._doc_opened = True
    client._lint_cancel = None
    old_queue: queue.Queue[dict | None] = queue.Queue()
    client.stdout_queue = old_queue
    released = threading.Event()
    order: list[str] = []

    def old_reader(out_queue: queue.Queue[dict | None]) -> None:
        released.wait(2.0)
        out_queue.put(None)

    old_thread = threading.Thread(target=old_reader, args=(old_queue,), daemon=True)
    old_thread.start()
    client.stdout_thread = old_thread

    dead = MagicMock()
    dead.poll.return_value = 0
    dead.stdin = None
    dead.stdout = BytesIO(b"")
    client.proc = dead

    def wrapped_join(thread: threading.Thread | None) -> None:
        order.append("join")
        released.set()
        HarperLSClient._join_stdout_thread(client, thread)

    def fake_read_loop(out_queue: queue.Queue[dict | None], stdout: Any) -> None:
        del out_queue, stdout
        order.append("new-reader")

    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    fake_proc.stdout = BytesIO(b"")
    fake_proc.stdin = BytesIO()
    try:
        with (
            patch.object(client, "_join_stdout_thread", wrapped_join),
            patch.object(client, "_read_loop", fake_read_loop),
            patch.object(client, "_send_request", lambda *_a, **_k: {"id": 1, "result": {}}),
            patch.object(client, "_write", lambda _payload: None),
            patch("plugin.framework.managed_subprocess.subprocess.Popen", return_value=fake_proc),
        ):
            client._initialize()
        if client.stdout_thread is not None:
            client.stdout_thread.join(timeout=1.0)
        assert order[0] == "join"
        assert order.index("join") < order.index("new-reader")
        assert client.stdout_queue is not old_queue
        assert old_queue.get_nowait() is None
    finally:
        old_thread.join(timeout=1.0)
        if client.stdout_thread is not None and client.stdout_thread.is_alive():
            client.stdout_thread.join(timeout=1.0)


def test_read_loop_uses_captured_stream_not_current_proc() -> None:
    client = HarperLSClient.__new__(HarperLSClient)
    client.proc = MagicMock()
    client.proc.stdout = BytesIO(b"")
    old_stream = BytesIO(b"")
    out_queue: queue.Queue[dict | None] = queue.Queue()
    frame = {"jsonrpc": "2.0", "method": "test"}
    calls: list[Any] = []

    def mock_read_frame(stream: Any) -> dict[str, Any] | None:
        calls.append(stream)
        if len(calls) == 1:
            return frame
        return None

    with patch("plugin.writer.locale.harper.json_rpc_framing.read_frame", side_effect=mock_read_frame):
        client._read_loop(out_queue, old_stream)

    assert len(calls) == 2
    assert all(stream is old_stream for stream in calls)
    assert not any(stream is client.proc.stdout for stream in calls)
    assert out_queue.get_nowait() == frame
    assert out_queue.get_nowait() is None


def test_read_cancel_does_not_wait_for_lint_budget() -> None:
    client = HarperLSClient.__new__(HarperLSClient)
    client.proc = MagicMock()
    client.stdout_queue = queue.Queue()
    client._lint_cancel = threading.Event()

    def cancel_soon() -> None:
        time.sleep(0.05)
        assert client._lint_cancel is not None
        client._lint_cancel.set()

    threading.Thread(target=cancel_soon, daemon=True).start()
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="cancelled"):
        client._read(time.monotonic() + 30.0)
    assert time.monotonic() - started < 2.0


def test_off_caller_timeout_cancels_worker_and_releases_lock() -> None:
    """After the caller budget, the worker must drop ``runtime.lock`` promptly."""

    started = threading.Event()
    client = MagicMock()
    client.is_alive.return_value = True

    def lint(
        text: str,
        bcp47: str = "en-US",
        *,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[object]:
        del text, bcp47, deadline
        started.set()
        limit = time.monotonic() + 5.0
        while cancel_event is None or not cancel_event.is_set():
            if time.monotonic() > limit:
                raise AssertionError("worker was not cancelled")
            time.sleep(0.02)
        raise TimeoutError("Harper LSP operation cancelled")

    client.lint.side_effect = lint

    def fake_wait(done: threading.Event, ctx: object, *, timeout: float) -> bool:
        del done, ctx, timeout
        assert started.wait(2.0)
        return False

    _ready_runtime(client)

    t0 = time.monotonic()
    with (
        patch("plugin.framework.vcl_pumping.wait_while_pumping", fake_wait),
        patch("plugin.writer.locale.harper.harper_ensure_ready_async") as mock_ensure,
    ):
        assert harper_try_lint("Hi.", "/tmp", bcp47="en-US", ctx=object()) is None
    mock_ensure.assert_called_once()
    assert time.monotonic() - t0 < 3.0
    assert harper_module.runtime.lock.acquire(timeout=0.5)
    harper_module.runtime.lock.release()


def test_harper_try_lint_main_thread_budget_cancels() -> None:
    recorded_deadline: list[float] = []
    cancel_seen = threading.Event()

    def fake_lint_now(
        text: str,
        bcp47: str = "en-US",
        *,
        deadline: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        del text, bcp47
        if deadline is not None:
            recorded_deadline.append(deadline)
        limit = time.monotonic() + 5.0
        while cancel_event is None or not cancel_event.is_set():
            if time.monotonic() > limit:
                raise AssertionError("cancel_event was not set")
            time.sleep(0.02)
        cancel_seen.set()
        raise TimeoutError("Harper LSP operation cancelled")

    t0 = time.monotonic()
    # The main thread uses _DIALOG_LINT_BUDGET_SEC, not the 15 s _LINT_BUDGET_SEC.
    with patch("plugin.framework.queue_executor.main.is_current", return_value=True), \
         patch("plugin.writer.locale.harper._DIALOG_LINT_BUDGET_SEC", 0.2), \
         patch.object(harper_module.runtime, "lint_now", side_effect=fake_lint_now), \
         patch("plugin.writer.locale.harper.harper_ensure_ready_async"):
        res = harper_try_lint("Hi.", "/tmp", bcp47="en-US", ctx=object())
    elapsed = time.monotonic() - t0

    assert elapsed < 2.5
    assert cancel_seen.is_set()
    assert len(recorded_deadline) == 1
    assert 0.1 < recorded_deadline[0] - t0 < 1.0
    assert res is None


def test_harper_try_lint_off_main_keeps_lint_budget() -> None:
    recorded_timeout: list[float] = []

    def fake_wait(done: threading.Event, ctx: object, *, timeout: float) -> bool:
        del done, ctx
        recorded_timeout.append(timeout)
        return False

    with patch("plugin.framework.queue_executor.main.is_current", return_value=False), \
         patch("plugin.framework.vcl_pumping.wait_while_pumping", side_effect=fake_wait), \
         patch("plugin.writer.locale.harper.harper_ensure_ready_async"):
        res = harper_try_lint("Hi.", "/tmp", bcp47="en-US", ctx=object())

    assert len(recorded_timeout) == 1
    assert recorded_timeout[0] > 14
    assert res is None


def test_lsp_range_to_offset_unicode_line_separator() -> None:
    text = "x\na\u2028b teh"
    assert lsp_range_to_offset(text, 1, 4) == 6


def test_abort_lint_closes_client_without_taking_lock() -> None:
    """abort_lint closes linting_client without acquiring runtime.lock."""
    runtime = harper_module.runtime
    client = MagicMock()
    client.is_alive.return_value = True
    started = threading.Event()
    unblock = threading.Event()

    def blocking_lint(*_args: Any, **_kwargs: Any) -> list[Any]:
        started.set()
        unblock.wait(5.0)
        return []

    client.lint.side_effect = blocking_lint
    _ready_runtime(client)

    worker = threading.Thread(target=runtime.lint_now, args=("Hi.", "en-US"), name="test-abort-lint-worker")
    worker.start()
    try:
        assert started.wait(timeout=2.0)
        assert runtime.linting_client is client
        assert runtime.lock.locked()
        runtime.abort_lint()
        client.close.assert_called_once()
    finally:
        unblock.set()
        worker.join(timeout=2.0)

    assert runtime.linting_client is None
    runtime.abort_lint()


def test_run_lint_off_caller_thread_closes_client_on_cancel_timeout() -> None:
    """When a cancelled lint wait times out joining the worker, client.close() is called."""
    started = threading.Event()
    client = MagicMock()
    client.is_alive.return_value = True
    unblock = threading.Event()

    def blocked_lint(*args: object, **kwargs: object) -> list[object]:
        del args, kwargs
        started.set()
        unblock.wait(5.0)
        return []

    client.lint.side_effect = blocked_lint

    def fake_wait(done: threading.Event, ctx: object, *, timeout: float) -> bool:
        del done, ctx, timeout
        assert started.wait(2.0)
        return False

    _ready_runtime(client)

    with (
        patch("plugin.framework.vcl_pumping.wait_while_pumping", fake_wait),
        patch("plugin.writer.locale.harper._HARPER_CANCEL_JOIN_SEC", 0.05),
        patch("plugin.writer.locale.harper.harper_ensure_ready_async") as mock_ensure,
    ):
        assert harper_try_lint("Hi.", "/tmp", bcp47="en-US", ctx=object()) is None
    mock_ensure.assert_called_once()

    unblock.set()
    client.close.assert_called_once()
    assert harper_module.runtime.lock.acquire(timeout=0.5)
    harper_module.runtime.lock.release()


def test_lint_with_client_maps_diagnostics_against_normalized_text() -> None:
    """Diagnostics returned by Harper must be mapped against normalized lint_text."""
    client = MagicMock()
    raw_text = "foo\u00a0bar teh"
    normalized_text = "foo bar teh"
    assert harper_module.normalize_spaces_1to1(raw_text) == normalized_text

    mock_diagnostic = {
        "diagnostic": {
            "range": {"start": {"line": 0, "character": 8}, "end": {"line": 0, "character": 11}},
            "message": "Did you mean 'the'?",
            "code": "Typo",
        },
        "suggestions": ["the"],
    }
    client.lint.return_value = [mock_diagnostic]

    with patch("plugin.writer.locale.harper._diagnostics_to_errors", wraps=harper_module._diagnostics_to_errors) as mock_diag:
        with harper_module.runtime.lock:
            out = harper_module.runtime._lint_with_client(client, raw_text, "en-US")

        mock_diag.assert_called_once_with(raw_text, [mock_diagnostic], normalized_text)

    client.lint.assert_called_once()
    assert client.lint.call_args[0][0] == normalized_text

    assert len(out["errors"]) == 1
    assert out["errors"][0]["wrong"] == "teh"
    assert out["errors"][0]["n_error_start"] == 8
    assert out["errors"][0]["n_error_length"] == 3


def test_ensure_failure_while_resolving_sets_failed_and_cooldown_allows_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ensure failure while RESOLVING ends in FAILED with failed_at set, allowing restart after cooldown."""
    _resolving_runtime()
    assert harper_module.runtime.state is HarperRuntimeState.RESOLVING

    with patch("plugin.writer.locale.harper.get_harper_binary", side_effect=RuntimeError("binary not found")):
        harper_module.runtime.ensure_body("/tmp", "en-US")

    assert harper_module.runtime.state is HarperRuntimeState.FAILED
    assert harper_module.runtime.failed_at > 0.0

    # During cooldown, ensure cannot start
    with patch("plugin.framework.worker_pool.run_in_background") as mock_bg:
        assert harper_module.harper_ensure_ready_async("/tmp", "en-US") is False
        mock_bg.assert_not_called()

    # After cooldown expires, ensure can start
    monkeypatch.setattr(harper_module, "_HARPER_FAIL_COOLDOWN_SEC", 0.0)
    with patch("plugin.framework.worker_pool.run_in_background") as mock_bg:
        assert harper_module.harper_ensure_ready_async("/tmp", "en-US") is True
        mock_bg.assert_called_once()


def test_ensure_async_grows_pause_after_second_start_failure() -> None:
    """After a second failed start, ensure waits 60 s: refuse at 31 s, accept at 61 s."""

    def _fail(*_args: Any, **_kwargs: Any) -> str:
        raise OSError("harper-ls missing")

    with patch.object(harper_module, "get_harper_binary", side_effect=_fail):
        harper_module.runtime.ensure_body("/tmp", "en-US")
        harper_module.runtime.ensure_body("/tmp", "en-US")

    assert harper_module.runtime.start_failures == 2
    harper_module.runtime.failed_at -= 31.0
    with patch("plugin.framework.worker_pool.run_in_background") as mock_bg:
        assert harper_module.harper_ensure_ready_async("/tmp", "en-US") is False
        mock_bg.assert_not_called()

    harper_module.runtime.failed_at -= 30.0
    with patch("plugin.framework.worker_pool.run_in_background") as mock_bg:
        assert harper_module.harper_ensure_ready_async("/tmp", "en-US") is True
        mock_bg.assert_called_once()


def _wrap_harper_failure(msg: str, cause: BaseException) -> RuntimeError:
    try:
        raise RuntimeError(msg) from cause
    except RuntimeError as exc:
        return exc


def _api_harper_failure(cause: BaseException) -> RuntimeError:
    return _wrap_harper_failure(f"Harper releases API request failed: {cause}", cause)


@pytest.mark.parametrize(
    ("download", "exc", "expected"),
    [
        (
            True,
            _wrap_harper_failure(
                "Harper releases API request failed: <urlopen error CERTIFICATE_VERIFY_FAILED>",
                urllib.error.URLError(ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")),
            ),
            "couldn't download the grammar checker. It tries again while you write.",
        ),
        (
            True,
            RuntimeError("Harper asset harper-ls-x86_64-unknown-linux-gnu.tar.gz not found in latest release v2"),
            "couldn't download the grammar checker. It tries again while you write.",
        ),
        (
            True,
            RuntimeError("Harper release asset is missing a sha256 digest"),
            "couldn't download the grammar checker. It tries again while you write.",
        ),
        (
            False,
            _wrap_harper_failure(
                "Failed to start/initialize harper-ls: [Errno 13] Permission denied: '/home/u/Downloads/LOPortable/user/harper/harper-ls'",
                PermissionError(13, "Permission denied"),
            ),
            "couldn't start the grammar checker. It tries again while you write.",
        ),
        (
            False,
            _wrap_harper_failure(
                "Failed to start/initialize harper-ls: Harper LSP operation timed out",
                TimeoutError("Harper LSP operation timed out"),
            ),
            "couldn't start the grammar checker. It tries again while you write.",
        ),
        (
            True,
            _api_harper_failure(urllib.error.HTTPError("https://api.github.com/x", 403, "rate limit exceeded", {}, None)),
            "couldn't download the grammar checker (GitHub request limit). It tries again while you write.",
        ),
        (
            True,
            _api_harper_failure(urllib.error.HTTPError("https://api.github.com/x", 403, "Forbidden", {}, None)),
            "couldn't download the grammar checker. It tries again while you write.",
        ),
        (
            True,
            _api_harper_failure(urllib.error.HTTPError("https://api.github.com/x", 500, "Server Error", {}, None)),
            "couldn't download the grammar checker. It tries again while you write.",
        ),
        (
            True,
            _api_harper_failure(urllib.error.URLError(OSError("Tunnel connection failed: 407 Proxy Authentication Required"))),
            "couldn't download the grammar checker (proxy). It tries again while you write.",
        ),
        (
            True,
            _wrap_harper_failure(
                "Failed to auto-download Harper binary: [Errno 28] No space left on device",
                OSError(28, "No space left on device"),
            ),
            "couldn't download the grammar checker. It tries again while you write.",
        ),
    ],
)
def test_harper_start_failure_message_uses_stage_and_chain(
    download: bool, exc: BaseException, expected: str
) -> None:
    assert harper_module.harper_start_failure_message(exc, download=download) == expected


def test_harper_initialize_spawns_through_managed_subprocess() -> None:
    init_response = _make_lsp_chunk(
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"capabilities": {}}}).encode("utf-8")
    )
    mock_proc = _mock_harper_lsp_stream([init_response])
    with patch("plugin.framework.managed_subprocess.subprocess.Popen", return_value=mock_proc):
        client = HarperLSClient("/bin/harper-ls", bcp47="en-US")
        try:
            assert client.proc is mock_proc
        finally:
            client.close()


@pytest.mark.timeout(15)
def test_harper_reinitialize_uses_a_new_managed_subprocess() -> None:
    from plugin.framework.managed_subprocess import ManagedSubprocess as RealManagedSubprocess

    client = HarperLSClient.__new__(HarperLSClient)
    client.binary_path = "/bin/harper-ls"
    client.user_config_dir = ""
    client._bcp47 = "en-US"
    client.heartbeat_fn = None
    client._doc_version = 0
    client._doc_opened = False
    client._lint_cancel = None
    client.request_id = 0
    client._lsp_settings = {}
    client.uri = "file:///tmp/test.txt"

    dead = MagicMock()
    dead.poll.return_value = 0
    dead.stdin = None
    dead.stdout = BytesIO(b"")
    client.proc = dead

    finished_thread = threading.Thread(target=lambda: None)
    finished_thread.start()
    finished_thread.join()
    client.stdout_thread = finished_thread

    managed_instances: list[RealManagedSubprocess] = []

    def spy_managed(*args: Any, **kwargs: Any) -> RealManagedSubprocess:
        inst = RealManagedSubprocess(*args, **kwargs)
        managed_instances.append(inst)
        return inst

    popen_calls: list[Any] = []

    def fake_read_loop(out_queue: queue.Queue[dict[str, Any] | None], stdout: Any) -> None:
        del stdout
        out_queue.put(None)

    def fake_popen(*args: Any, **kwargs: Any) -> MagicMock:
        popen_calls.append(args)
        proc = MagicMock()
        proc.poll.return_value = None
        proc.stdout = BytesIO(b"")
        proc.stdin = BytesIO()
        proc.wait.side_effect = lambda timeout=None: 0
        proc.terminate.return_value = None
        return proc

    try:
        with (
            patch("plugin.writer.locale.harper.ManagedSubprocess", side_effect=spy_managed),
            patch("plugin.framework.managed_subprocess.subprocess.Popen", side_effect=fake_popen),
            patch.object(client, "_read_loop", fake_read_loop),
            patch.object(client, "_send_request", lambda *_a, **_k: {"id": 1, "result": {}}),
            patch.object(client, "_write", lambda _payload: None),
        ):
            client._initialize()
            client._initialize()

        assert len(managed_instances) == 2
        assert len(popen_calls) == 2
        assert managed_instances[0] is not managed_instances[1]
        assert type(client.stdout_thread) is threading.Thread
    finally:
        client.close()
        if client.stdout_thread is not None and client.stdout_thread.is_alive():
            client.stdout_thread.join(timeout=1.0)


def test_harper_close_order_when_terminate_succeeds() -> None:
    client = HarperLSClient.__new__(HarperLSClient)
    client._doc_opened = True
    client.stdout_thread = None

    events: list[str] = []
    mock_stdin = MagicMock()
    mock_stdin.close.side_effect = lambda: events.append("stdin.close")
    mock_stdout = MagicMock()
    mock_stdout.close.side_effect = lambda: events.append("stdout.close")

    mock_proc = MagicMock()
    mock_proc.stdin = mock_stdin
    mock_proc.stdout = mock_stdout
    mock_proc.poll.return_value = None
    mock_proc.terminate.side_effect = lambda: events.append("terminate")
    mock_proc.wait.side_effect = lambda timeout: events.append(f"wait({timeout})")

    client.proc = mock_proc

    with patch("plugin.framework.managed_subprocess.kill_process_tree") as mock_kill_tree:
        client.close()

    # Order guards the Windows deadlock in HarperLSClient.close (stdout closed only after process death; no stdin write).
    assert events == ["stdin.close", "terminate", "wait(0.5)", "stdout.close"]
    mock_proc.kill.assert_not_called()
    assert client.proc is None
    mock_kill_tree.assert_not_called()
    mock_stdin.write.assert_not_called()


def test_harper_close_kills_only_when_wait_raises() -> None:
    client = HarperLSClient.__new__(HarperLSClient)
    client._doc_opened = True
    client.stdout_thread = None

    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    mock_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="harper-ls", timeout=0.5),
        None,
    ]
    client.proc = mock_proc

    client.close()

    mock_proc.terminate.assert_called_once()
    mock_proc.kill.assert_called_once()
    assert mock_proc.wait.call_count == 2
    assert mock_proc.wait.call_args_list[0].kwargs == {"timeout": 0.5}
    assert mock_proc.wait.call_args_list[1].kwargs == {"timeout": 0.5}


def test_harper_close_returns_after_pipes_when_already_exited() -> None:
    client = HarperLSClient.__new__(HarperLSClient)
    client._doc_opened = True
    client.stdout_thread = None

    mock_proc = MagicMock()
    mock_proc.poll.return_value = 0
    mock_stdin = MagicMock()
    mock_stdout = MagicMock()
    mock_proc.stdin = mock_stdin
    mock_proc.stdout = mock_stdout
    client.proc = mock_proc

    client.close()

    mock_stdin.close.assert_called_once()
    mock_stdout.close.assert_called_once()
    mock_proc.terminate.assert_not_called()
    mock_proc.kill.assert_not_called()


def test_harper_close_swallows_pipe_close_errors() -> None:
    client = HarperLSClient.__new__(HarperLSClient)
    client._doc_opened = True
    client.stdout_thread = None

    mock_proc = MagicMock()
    mock_proc.poll.return_value = None
    mock_stdin = MagicMock()
    mock_stdin.close.side_effect = OSError("closed")
    mock_stdout = MagicMock()
    mock_proc.stdin = mock_stdin
    mock_proc.stdout = mock_stdout
    client.proc = mock_proc

    client.close()

    mock_stdin.close.assert_called_once()
    mock_stdout.close.assert_called_once()
    mock_proc.terminate.assert_called_once()


def test_lint_keeps_constructor_heartbeat() -> None:
    client = _bare_harper_client()
    calls: list[dict[str, str]] = []
    recorder = calls.append
    client.heartbeat_fn = recorder
    with (
        patch.object(client, "_sync_document"),
        patch.object(client, "_collect_diagnostics", return_value=[]),
        patch.object(client, "_suggestions_for_diagnostic"),
    ):
        client.lint("Hi.", bcp47="en-US")
    assert calls == []
    assert client.heartbeat_fn is recorder


def test_lint_restart_keeps_constructor_heartbeat() -> None:
    client = _bare_harper_client()
    heartbeat = MagicMock()
    client.heartbeat_fn = heartbeat
    mock_init = MagicMock()
    with (
        patch.object(client, "is_alive", return_value=False),
        patch.object(client, "_initialize", mock_init),
        patch.object(client, "_sync_document"),
        patch.object(client, "_collect_diagnostics", return_value=[]),
        patch.object(client, "_suggestions_for_diagnostic"),
    ):
        client.lint("Hi.", bcp47="en-US")
    mock_init.assert_called_once()
    assert client.heartbeat_fn is heartbeat


def test_shutdown_harper_runtime_is_a_quit_hook() -> None:
    from plugin.framework import quit_hooks

    assert shutdown_harper_runtime in quit_hooks._hooks


def test_shutdown_with_held_lock_aborts_in_flight_lint(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    client.is_alive.return_value = True
    started = threading.Event()
    release = threading.Event()

    def blocked_lint(*_args: Any, **_kwargs: Any) -> list[Any]:
        started.set()
        release.wait(5.0)
        return []

    client.lint.side_effect = blocked_lint
    _ready_runtime(client)

    worker = threading.Thread(target=harper_module.runtime.lint_now, args=("Hi.", "en-US"), name="test-shutdown-lint-worker")
    worker.start()
    try:
        assert started.wait(timeout=2.0)
        monkeypatch.setattr(harper_module, "_SHUTDOWN_LOCK_WAIT_SEC", 0.05)
        shutdown_harper_runtime()
        client.close.assert_called_once()
        assert harper_module.runtime.clients.get("/bin/harper-ls") is client
        assert harper_module.runtime.state is HarperRuntimeState.READY
    finally:
        release.set()
        worker.join(timeout=2.0)

    assert not harper_module.runtime.lock.locked()
    assert harper_module.runtime.linting_client is None


def test_read_and_handle_answers_multiple_server_requests() -> None:
    client = _bare_harper_client()
    written: list[dict[str, Any]] = []
    client.stdout_queue.put({"id": 1, "method": "workspace/configuration"})
    client.stdout_queue.put({"id": 2, "method": "window/workDoneProgress/create"})
    client.stdout_queue.put({"id": 99, "result": {}})
    with patch.object(client, "_write", side_effect=written.append):
        msg = client._read_and_handle(time.monotonic() + 1.0)
    assert msg == {"id": 99, "result": {}}
    assert len(written) == 2


def test_ensure_body_ready_ends_status_bar_indicator() -> None:
    from plugin.writer.locale import grammar_obs

    sink = grammar_obs.StatusBarGrammarStatus()
    mock_indicator = MagicMock()
    sink._indicator = mock_indicator
    grammar_obs.set_grammar_status(sink)
    client = MagicMock()
    client.is_alive.return_value = True
    try:
        with (
            patch("plugin.framework.queue_executor.main.post", side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None),
            patch.object(grammar_obs, "resolve_status_bar_frame", return_value=MagicMock()),
        ):
            _ready_runtime(client)
        mock_indicator.end.assert_called_once()
        assert not sink.is_active()
    finally:
        grammar_obs.set_grammar_status(None)


class _FakeHarperLS:
    """Scripted harper-ls: lints on didOpen/didChange, and on a configuration change republishes
    every open document without a version, using the text it already had."""

    def __init__(self, client: HarperLSClient) -> None:
        self.client = client
        self.docs: dict[str, tuple[str, int]] = {}
        self.sent: list[dict[str, Any]] = []

    def _publish(self, uri: str, version: int | None, text: str) -> None:
        start = text.find("speling")
        diags = [] if start < 0 else [{"range": {"start": {"line": 0, "character": start}, "end": {"line": 0, "character": start + 7}}, "message": "spelling"}]
        params: dict[str, Any] = {"uri": uri, "diagnostics": diags}
        if version is not None:
            params["version"] = version
        self.client.stdout_queue.put({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics", "params": params})

    def write(self, msg: dict[str, Any]) -> None:
        self.sent.append(msg)
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "textDocument/didOpen":
            td = params["textDocument"]
            self.docs[td["uri"]] = (td["text"], td["version"])
            self._publish(td["uri"], td["version"], td["text"])
        elif method == "textDocument/didChange":
            td = params["textDocument"]
            self.docs[td["uri"]] = (params["contentChanges"][0]["text"], td["version"])
            self._publish(td["uri"], td["version"], params["contentChanges"][0]["text"])
        elif method == "textDocument/didClose":
            self.docs.pop(params["textDocument"]["uri"], None)
        elif method == "workspace/didChangeConfiguration":
            for uri, (text, _version) in self.docs.items():
                self._publish(uri, None, text)
        elif "id" in msg:
            self.client.stdout_queue.put({"jsonrpc": "2.0", "id": msg["id"], "result": []})


def test_lint_dialect_switches_do_not_reuse_previous_diagnostics() -> None:
    """Repeated dialect switches must return each text's own diagnostics, not the previous text's."""
    client = _bare_harper_client()
    client._doc_opened = False
    server = _FakeHarperLS(client)
    seq = [
        ("en-US", "This is an test sentence with a speling mistake in it.", 1),
        ("en-GB", "The colour of the sky is blue and nothing is wrong here.", 0),
        ("en-GB", "This is an test sentence with a speling mistake in it.", 1),
        ("en-US", "The color of the sky is blue and nothing is wrong here.", 0),
        ("en-GB", "The colour of the sky is blue and nothing is wrong here.", 0),
        ("en-US", "The colour of the sky is blue with a speling mistake.", 1),
    ]
    with patch.object(client, "_write", server.write):
        counts = [len(client.lint(text, loc)) for loc, text, _expected in seq]
    assert counts == [expected for _loc, _text, expected in seq]
    opens = [m["params"]["textDocument"]["uri"] for m in server.sent if m.get("method") == "textDocument/didOpen"]
    assert len(opens) == 5  # first lint plus one fresh document per dialect change
    assert len(set(opens)) == len(opens)


def test_harper_start_failure_status_pause_then_ready_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed first start shows the reason once, ends the bar, then a later start checks."""
    from plugin.writer.locale.ai_grammar_proofreader import WriterAgentAiGrammarProofreader
    from plugin.writer.locale.grammar_obs import StatusBarGrammarStatus, set_grammar_status
    from plugin.writer.locale.grammar_settings import GrammarProfile

    def _download_failed(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("Harper releases API request failed: no connection") from urllib.error.URLError("no connection")

    sink = StatusBarGrammarStatus()
    set_grammar_status(sink)
    mock_indicator = MagicMock()
    mock_frame = MagicMock()
    mock_frame.createStatusIndicator.return_value = mock_indicator
    monkeypatch.setattr("plugin.writer.locale.grammar_obs._HARPER_START_FAILURE_VISIBLE_SEC", 0.0)

    ctx = MagicMock()
    with (
        patch("plugin.framework.logging.init_logging"),
        patch("plugin.writer.locale.grammar_persistence.grammar_registry.register_live_proofreader"),
        patch("plugin.writer.locale.harper.maybe_start_harper_async"),
    ):
        pr = WriterAgentAiGrammarProofreader(ctx)
    pr._profile = GrammarProfile("harper", "harper", False)

    with (
        patch.object(harper_module, "get_harper_binary", side_effect=_download_failed),
        patch("plugin.writer.locale.grammar_obs.desktop_create_is_unsafe", return_value=False),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_obs.resolve_status_bar_frame", return_value=None),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        harper_module.runtime.ensure_body("/tmp", "en-US")

    assert harper_module.runtime.state is HarperRuntimeState.FAILED
    mock_indicator.start.assert_not_called()

    with (
        patch("plugin.framework.config.user_config_dir", return_value="/tmp"),
        patch("plugin.writer.locale.harper.harper_try_lint", return_value=None),
        patch("plugin.writer.locale.grammar_obs.desktop_create_is_unsafe", return_value=False),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_obs.resolve_status_bar_frame", return_value=mock_frame),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
        patch("plugin.writer.locale.grammar_ignore_rules.doc_ignored_rules", return_value=set()),
        patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=()),
    ):
        pr._try_harper_fast_path("doc", "en-US", [(0, 6, "Hello.")], [], checker_identity="harper")
        shown = mock_indicator.start.call_args.args[0]
        assert "Starting" not in shown
        assert "couldn't download the grammar checker (no connection)" in shown
        handle = sink._dismiss_handle
        assert handle is not None
        handle.join(timeout=2.0)
        mock_indicator.end.assert_called()
        assert sink._indicator is None

        mock_indicator.start.reset_mock()
        mock_indicator.setText.reset_mock()
        mock_indicator.end.reset_mock()
        pr._try_harper_fast_path("doc", "en-US", [(0, 12, "Second one.")], [], checker_identity="harper")
        mock_indicator.start.assert_not_called()
        mock_indicator.setText.assert_not_called()

    client = MagicMock()
    client.is_alive.return_value = True
    with (
        patch("plugin.writer.locale.grammar_obs.desktop_create_is_unsafe", return_value=False),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_obs.resolve_status_bar_frame", return_value=mock_frame),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
        patch.object(sink, "ready", wraps=sink.ready) as mock_ready,
    ):
        _ready_runtime(client)
    assert harper_module.runtime.start_failures == 0
    mock_ready.assert_called_once()
    assert mock_ready.call_args.kwargs.get("result") == "Harper ready"
    assert harper_module.runtime.is_ready()

    combined: list[dict[str, Any]] = []
    with (
        patch("plugin.framework.config.user_config_dir", return_value="/tmp"),
        patch("plugin.writer.locale.harper.harper_try_lint", return_value={"errors": []}) as mock_lint,
        patch("plugin.writer.locale.grammar_ignore_rules.doc_ignored_rules", return_value=set()),
        patch("plugin.writer.locale.grammar_ignore_rules.ignored_rules_snapshot", return_value=()),
        patch("plugin.writer.locale.grammar_proofread_cache.normalize_errors_for_text", return_value=[]),
        patch("plugin.writer.locale.grammar_proofread_cache.cache_put_sentence"),
        patch("plugin.writer.locale.grammar_obs.desktop_create_is_unsafe", return_value=False),
        patch("plugin.writer.locale.grammar_settings.is_grammar_enabled", return_value=True),
        patch("plugin.writer.locale.grammar_obs.get_ctx", return_value=MagicMock()),
        patch("plugin.writer.locale.grammar_obs.resolve_status_bar_frame", return_value=mock_frame),
        patch(
            "plugin.framework.queue_executor.main.post",
            side_effect=lambda fn, *args, **_kw: fn(*args) if callable(fn) else None,
        ),
    ):
        pr._try_harper_fast_path("doc", "en-US", [(0, 6, "Hello.")], combined, checker_identity="harper")
    mock_lint.assert_called_once()


def _wait_lint_done(done: threading.Event, _ctx: Any, *, timeout: float, poll_sec: float = 0.075) -> bool:
    del poll_sec
    return done.wait(timeout=timeout)


def _restart_ready_scripted(client: HarperLSClient) -> None:
    """Bring Harper back with *client* as the live harper-ls stand-in."""
    with (
        patch.object(harper_module, "get_harper_binary", return_value="/bin/harper-ls"),
        patch.object(harper_module, "HarperLSClient", return_value=client),
        patch.object(harper_module, "get_grammar_status"),
    ):
        harper_module.runtime.ensure_body("/tmp", "en-US")
    assert harper_module.runtime.is_ready()


_RESTART_DELAY_SEC = 0.3
_RESTART_GAP_SEC = 0.1


def _record_broadcasts(broadcasts: list[float], broadcasted: threading.Event) -> None:
    broadcasts.append(time.monotonic())
    broadcasted.set()


def _dead_ready_client() -> HarperLSClient:
    client = _bare_harper_client()
    _ready_runtime(client)
    client.proc.poll.return_value = 1
    return client


def test_missed_lint_broadcasts_once_after_restart_walk(monkeypatch: pytest.MonkeyPatch) -> None:
    """A None during the walk, then ready at once, still broadcasts once after that None."""
    monkeypatch.setattr(harper_module, "_HARPER_PROOFREAD_AGAIN_DELAY_SEC", _RESTART_DELAY_SEC)
    _dead_ready_client()
    broadcasts: list[float] = []
    broadcasted = threading.Event()

    with (
        patch("plugin.framework.vcl_pumping.wait_while_pumping", side_effect=_wait_lint_done),
        patch.object(harper_module, "harper_ensure_ready_async", return_value=True),
        patch.object(harper_module, "_schedule_proofread_again", side_effect=lambda: _record_broadcasts(broadcasts, broadcasted)),
    ):
        last = time.monotonic()
        assert harper_try_lint("They is late.", "/tmp", bcp47="en-US", ctx=object()) is None
        _restart_ready_scripted(_bare_harper_client())
        assert broadcasted.wait(timeout=2.0)
        time.sleep(_RESTART_DELAY_SEC * 0.5)
        assert len(broadcasts) == 1
        assert broadcasts[0] - last >= _RESTART_DELAY_SEC


def test_two_missed_sentences_broadcast_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two sentences that both got None lead to one delayed broadcast after the last None."""
    monkeypatch.setattr(harper_module, "_HARPER_PROOFREAD_AGAIN_DELAY_SEC", _RESTART_DELAY_SEC)
    _dead_ready_client()
    broadcasts: list[float] = []
    broadcasted = threading.Event()

    with (
        patch("plugin.framework.vcl_pumping.wait_while_pumping", side_effect=_wait_lint_done),
        patch.object(harper_module, "harper_ensure_ready_async", return_value=True),
        patch.object(harper_module, "_schedule_proofread_again", side_effect=lambda: _record_broadcasts(broadcasts, broadcasted)),
    ):
        assert harper_try_lint("They is late.", "/tmp", bcp47="en-US", ctx=object()) is None
        time.sleep(_RESTART_GAP_SEC)
        last = time.monotonic()
        assert harper_try_lint("We was here.", "/tmp", bcp47="en-US", ctx=object()) is None
        _restart_ready_scripted(_bare_harper_client())
        assert broadcasted.wait(timeout=2.0)
        time.sleep(_RESTART_DELAY_SEC * 0.5)
        assert len(broadcasts) == 1
        assert broadcasts[0] - last >= _RESTART_DELAY_SEC


def test_none_after_broadcast_waits_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later None after the delayed broadcast starts the wait again."""
    monkeypatch.setattr(harper_module, "_HARPER_PROOFREAD_AGAIN_DELAY_SEC", _RESTART_DELAY_SEC)
    _dead_ready_client()
    broadcasts: list[float] = []
    broadcasted = threading.Event()

    with (
        patch("plugin.framework.vcl_pumping.wait_while_pumping", side_effect=_wait_lint_done),
        patch.object(harper_module, "harper_ensure_ready_async", return_value=True),
        patch.object(harper_module, "_schedule_proofread_again", side_effect=lambda: _record_broadcasts(broadcasts, broadcasted)),
    ):
        last = time.monotonic()
        assert harper_try_lint("They is late.", "/tmp", bcp47="en-US", ctx=object()) is None
        restarted = _bare_harper_client()
        _restart_ready_scripted(restarted)
        assert broadcasted.wait(timeout=2.0)
        assert len(broadcasts) == 1
        assert broadcasts[0] - last >= _RESTART_DELAY_SEC
        restarted.proc.poll.return_value = 1
        broadcasted.clear()
        last = time.monotonic()
        assert harper_try_lint("They is late.", "/tmp", bcp47="en-US", ctx=object()) is None
        _restart_ready_scripted(_bare_harper_client())
        assert broadcasted.wait(timeout=2.0)
        assert len(broadcasts) == 2
        assert broadcasts[1] - last >= _RESTART_DELAY_SEC


def test_none_while_failed_does_not_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    """A None while Harper is FAILED does not broadcast when the wait ends."""
    monkeypatch.setattr(harper_module, "_HARPER_PROOFREAD_AGAIN_DELAY_SEC", _RESTART_DELAY_SEC)
    _failed_runtime(monkeypatch, cooled_down=False)
    broadcasts: list[float] = []
    broadcasted = threading.Event()

    with (
        patch("plugin.framework.vcl_pumping.wait_while_pumping", side_effect=_wait_lint_done),
        patch.object(harper_module, "harper_ensure_ready_async", return_value=True),
        patch.object(harper_module, "_schedule_proofread_again", side_effect=lambda: _record_broadcasts(broadcasts, broadcasted)),
    ):
        assert harper_try_lint("They is late.", "/tmp", bcp47="en-US", ctx=object()) is None
        assert not broadcasted.wait(timeout=_RESTART_DELAY_SEC + 0.15)
        assert broadcasts == []


@pytest.mark.parametrize("exc", [HarperLockTimeoutError("lock"), RuntimeError("EOF")])
def test_lint_exception_none_broadcasts_after_delay(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    """Lock timeout and a lint crash each wait one delay after the None, then broadcast once."""
    monkeypatch.setattr(harper_module, "_HARPER_PROOFREAD_AGAIN_DELAY_SEC", _RESTART_DELAY_SEC)
    _ready_runtime(_bare_harper_client())
    broadcasts: list[float] = []
    broadcasted = threading.Event()

    with (
        patch("plugin.framework.vcl_pumping.wait_while_pumping", side_effect=_wait_lint_done),
        patch.object(harper_module, "harper_ensure_ready_async", return_value=True),
        patch.object(harper_module, "_schedule_proofread_again", side_effect=lambda: _record_broadcasts(broadcasts, broadcasted)),
        patch.object(harper_module.HarperRuntime, "lint_now", side_effect=exc),
    ):
        last = time.monotonic()
        assert harper_try_lint("They is late.", "/tmp", bcp47="en-US", ctx=object()) is None
        # A lock timeout leaves Harper ready, so the timer alone brings the broadcast.
        if not isinstance(exc, HarperLockTimeoutError):
            _restart_ready_scripted(_bare_harper_client())
        assert broadcasted.wait(timeout=2.0)
        time.sleep(_RESTART_DELAY_SEC * 0.5)
        assert len(broadcasts) == 1
        assert broadcasts[0] - last >= _RESTART_DELAY_SEC


def test_ready_without_missed_lint_does_not_delay_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing missed: warmup posts once, and the delayed recovery stays quiet."""
    monkeypatch.setattr(harper_module, "_HARPER_PROOFREAD_AGAIN_DELAY_SEC", 0.05)
    client = _bare_harper_client()
    broadcasts: list[str] = []
    with (
        patch.object(harper_module, "get_harper_binary", return_value="/bin/harper-ls"),
        patch.object(harper_module, "HarperLSClient", return_value=client),
        patch.object(harper_module, "get_grammar_status"),
        patch.object(harper_module, "_schedule_proofread_again", side_effect=lambda: broadcasts.append("PROOFREAD_AGAIN")),
    ):
        harper_module.runtime.ensure_body("/tmp", "en-US")
        assert broadcasts == ["PROOFREAD_AGAIN"]
        time.sleep(0.12)
        assert broadcasts == ["PROOFREAD_AGAIN"]
        assert harper_module.runtime.last_none_at is None


def test_harper_status_and_progress_strings_are_translated() -> None:
    status = MagicMock()
    client = _bare_harper_client()
    progress: list[str] = []
    with (
        patch.object(harper_module, "_", side_effect=lambda s: f"TR:{s}"),
        patch.object(harper_module, "get_harper_binary", return_value="/bin/harper-ls"),
        patch.object(harper_module, "HarperLSClient", return_value=client),
        patch.object(harper_module, "get_grammar_status", return_value=status),
        patch.object(harper_module, "_schedule_proofread_again"),
    ):
        harper_module.runtime.ensure_body("/tmp", "en-US")
    assert status.ready.call_args.kwargs["result"] == "TR:Harper ready"

    managed = MagicMock()
    managed.popen = MagicMock(stdout=BytesIO(b""))
    with (
        patch.object(harper_module, "_", side_effect=lambda s: f"TR:{s}"),
        patch.object(harper_module, "ManagedSubprocess", return_value=managed),
        patch.object(harper_module, "emit_progress", side_effect=lambda _cb, msg: progress.append(msg)),
        patch.object(harper_module.HarperLSClient, "_send_request", return_value={}),
        patch.object(harper_module.HarperLSClient, "_write"),
        patch.object(harper_module.HarperLSClient, "_read_loop"),
    ):
        HarperLSClient("/bin/harper-ls", bcp47="en-US")
    assert progress == ["TR:Starting harper-ls…", "TR:Initializing Harper LSP…"]
