from __future__ import annotations

from unittest.mock import MagicMock, patch

from plugin.chatbot.ppt_master import _run_ppt_master_venv_agent


def test_run_ppt_master_venv_agent_redacts_thinking_tool_arguments() -> None:
    thinking_lines: list[str] = []

    def fake_turn(*, on_worker_event, **_kwargs):
        on_worker_event(
            {
                "kind": "tool",
                "name": "fetch_asset",
                "arguments": {"api_key": "sk-ppt-secret", "url": "https://example.com/slide?key=ppt-key-1"},
            }
        )
        on_worker_event(
            {
                "kind": "tool",
                "name": "fetch_raw",
                "arguments": "https://example.com/raw?token=ppt-tok-2",
            }
        )
        return {"status": "ok"}

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.status_callback = None
    ctx.append_thinking_callback = thinking_lines.append
    ctx.send_cancellation = None

    with (
        patch("plugin.framework.queue_executor.main.run", return_value="ppt_master:test"),
        patch("plugin.ppt_master.venv.host.run_ppt_master_venv_turn", side_effect=fake_turn),
    ):
        _run_ppt_master_venv_agent(ctx, query="make deck")

    assert len(thinking_lines) == 2
    joined = "\n".join(thinking_lines)
    assert "sk-ppt-secret" not in joined
    assert "ppt-key-1" not in joined
    assert "ppt-tok-2" not in joined
    assert "Running tool: fetch_asset with " in thinking_lines[0]
    assert "Running tool: fetch_raw with https://example.com/raw" in thinking_lines[1]
