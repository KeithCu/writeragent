# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Seeded orders: one pretend tunnel program against the real tunnel manager, HTTP server and settings.

``WRITERAGENT_TUNNEL_SEED`` repeats one seed. ``WRITERAGENT_TUNNEL_ORDERS`` runs that many seeds.
Many orders need ``--timeout=0``: pytest's 60 s limit otherwise cuts the run off.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import os
import random
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import plugin.mcp_server as mcp
from plugin.framework import worker_pool
from plugin.framework.queue_executor import MainThread, Policy, main
from plugin.mcp_server import mcp_ui, tunnel as tm, tunnel_state
from tests.harness.order_runs import OrderFailure, OrderRun, planted, run_orders

PROGRAM = Path(__file__).parents[1] / "harness" / "fake_tunnel" / "program.py"
BINARY = {"cloudflare": "cloudflared", "bore": "bore", "ngrok": "ngrok", "tailscale": "tailscale"}
AUTH = {"cloudflare": "ERR Unauthorized: Invalid tunnel token\n", "bore": "Error: invalid secret\n", "ngrok": "ERROR: ERR_NGROK_105\n"}
# A shown address stays until the manager's exit callback has run; that happens before any reconnect.
GRACE = 0.6
TUNNEL_SEED_ENV = "WRITERAGENT_TUNNEL_SEED"
TUNNEL_ORDERS_ENV = "WRITERAGENT_TUNNEL_ORDERS"
_JUNK_X = "x" * 1000

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc to see which programs run")

# A planted mistake can break stop(). Cleanup calls this real stop, or a retry starts a program in the next test.
_REAL_STOP = tm.TunnelManager.stop


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _process_is_running(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class TunnelWorld:
    """One seed's pretend binaries, plan, and process log."""

    def __init__(self, run: OrderRun, folder: Path) -> None:
        self.run, self.folder, self.rng = run, folder, random.Random(run.seed)
        rng = self.rng
        self.t0 = time.monotonic()
        self.cfg: dict[str, Any] = {
            "mcp.mcp_enabled": True,
            "mcp.tunnel_enabled": rng.random() < 0.7,
            "mcp.mcp_port": _free_port(),
            "mcp.host": "localhost",
            "mcp.tunnel_provider": rng.choice(list(BINARY)),
            "mcp.tunnel_provider_token": "",
        }
        missing = rng.choice(list(BINARY)) if rng.random() < 0.2 else None
        for name in BINARY.values():
            if missing is None or name != BINARY[missing]:
                binary = folder / name
                binary.write_text(f"#!{sys.executable} -IS\n" + PROGRAM.read_text())
                binary.chmod(0o755)
        versions = {name: rng.choices(["ok", "slow", "hang", "fails"], [8, 2, 1, 1])[0] for name in BINARY.values()}
        self.off = rng.choices(["ok", "slow", "fails", "hang"], [6, 3, 1, 1])[0]
        (folder / "plan").write_text(json.dumps({"version": versions, "off": self.off, "runs": [self.build_run_steps() for _ in range(12)]}))
        run.record(f"plan {(folder / 'plan').read_text().replace(_JUNK_X, '')} missing={missing}")
        self.shown_since: float | None = None

    def build_run_steps(self) -> list[list[Any]]:
        rng = self.rng
        steps: list[list[Any]] = [["sleep", rng.choice([0, 0, 0.1, 0.4])]]
        if rng.random() < 0.2:
            steps.append(["deaf"])
        if rng.random() < 0.15:
            steps.append(["helper"])
        if rng.random() < 0.3:
            steps.append(
                rng.choice(
                    [
                        ["text", "INF Requesting new quick Tunnel on trycloudflare.com... see https://developers.cloudflare.com/x\n"],
                        ["bytes", [255, 254, 10], 50],
                        ["text", "x" * 300000 + "\n"],
                        ["text", "{\"broken\": \n"],
                        ["text", "https://\nlistening at \n"],
                    ]
                )
            )
        kind = rng.choices(["ok", "halves", "silent", "dies", "drop", "second", "auth", "close"], [6, 1, 1, 3, 3, 2, 1, 1])[0]
        if kind in ("ok", "drop", "second", "close"):
            steps.append(["url", 1])
        if kind == "halves":
            steps.append(["halves", 1])
        if kind == "dies":
            steps.append(["exit", rng.choice([0, 1, 255])])
        if kind == "drop":
            steps += [["sleep", rng.choice([0.05, 0.3, 0.8])], ["exit", 1]]
        if kind == "second":
            steps += [["sleep", rng.choice([0.1, 0.5])], ["text", "ERR Lost connection with the edge\n"], ["url", 2]]
        if kind == "auth":
            steps += [["text", "".join(AUTH.values())]]
        if kind == "close":
            steps += [["close"]]
        return steps

    def read_log(self) -> list[dict[str, Any]]:
        try:
            return [json.loads(line) for line in (self.folder / "log").read_text().splitlines()]
        except FileNotFoundError:
            return []

    def running_programs(self) -> list[dict[str, Any]]:
        """Running tunnel programs, with the last address each printed and whether planned steps have finished."""
        rows: dict[int, dict[str, Any]] = {}
        for event in self.read_log():
            if event["ev"] == "start":
                rows[event["pid"]] = dict(event, url=None, steps_done=False)
            elif event["ev"] == "url" and event["pid"] in rows:
                rows[event["pid"]]["url"] = event["url"]
            elif event["ev"] == "steps_done":
                rows[event["pid"]]["steps_done"] = True
        return [row for row in rows.values() if _process_is_running(row["pid"])]

    def running_helpers(self) -> list[int]:
        return [event["pid"] for event in self.read_log() if event["ev"] == "helper" and _process_is_running(event["pid"])]

    def record(self, text: str) -> None:
        self.run.record(f"{time.monotonic() - self.t0:.2f} {text}")


def run_order(run: OrderRun, folder: Path, settle: float) -> None:
    world = TunnelWorld(run, folder)
    rng, cfg = world.rng, world.cfg
    events = SimpleNamespace(emit=lambda *a, **k: None, subscribe=lambda *a, **k: None)
    services = SimpleNamespace(events=events)
    real_probe, real_delay, real_term = tm._run_version_probe, tunnel_state.compute_backoff_delay, worker_pool.AsyncProcess.terminate
    prev = (MainThread._policy, MainThread.designated, MainThread.poke)
    # System folders are left out so a missing program stays missing and no real tunnel can start.
    path = str(folder)
    before = set(threading.enumerate())
    mod = mcp.McpModule()
    mod.name = "mcp"
    MainThread.install(Policy.test_marshal, designated=threading.current_thread(), poke=lambda _mt: None)

    def get(key: str) -> Any:
        return cfg.get(key)

    with (
        patch.dict(os.environ, {"PATH": path}),
        patch.object(mcp, "get_config", get),
        patch.object(mcp, "get_secret_config", lambda key: ""),
        patch.object(mcp, "reload_cors_policy_from_config", lambda: None),
        patch.object(mcp, "register_quit_hook", lambda fn: None),
        patch.object(mcp.McpModule, "_register_mcp_routes", lambda self, s: None),
        patch.object(mcp.McpModule, "_mcp_routes_registered", lambda self: bool(cfg["mcp.mcp_enabled"])),
        patch.object(mcp.McpModule, "_unregister_mcp_routes", lambda self: None),
        patch.object(mcp.McpModule, "_show_start_failure_dialog", lambda self, ctx=None: world.record(self._formatted_start_failure())),
        patch.object(tm.config, "get_config_file_path", lambda: str(folder / "writeragent.json")),
        patch.object(tm, "_run_version_probe", lambda args, timeout: real_probe(args, timeout=1)),
        patch.object(tunnel_state, "compute_backoff_delay", lambda n: real_delay(n) / 20),
        patch.object(tunnel_state, "STABLE_CONNECTION_SECONDS", 0.7),
        patch.object(worker_pool.AsyncProcess, "terminate", lambda self, timeout=5.0: real_term(self, timeout=0.5)),
    ):
        try:
            mod.initialize(services)
            tunnel = mod.tunnel
            assert tunnel is not None
            reset = tunnel._providers["tailscale"].reset
            assert reset is not None
            real_reset = reset._reset_fn
            reset._reset_fn = lambda port, *, timeout=5: real_reset(port, timeout=1)

            def assert_shown_address_is_live() -> None:
                """A shown public address belongs to a running program."""
                url = tunnel.mcp_public_url()
                urls = [str(row["url"]) + "/mcp" for row in world.running_programs()]
                now = time.monotonic()
                if url and url not in urls:
                    world.shown_since = world.shown_since or now
                    # A helper inherits the program's stdout and stderr, so the reader threads never see EOF.
                    # AsyncProcess then waits up to 1.0 s for each of the two readers before it reports the exit.
                    if now - world.shown_since > (GRACE + 2.0 if world.running_helpers() else GRACE):
                        raise AssertionError(f"dead address shown: {url}, live {urls}")
                else:
                    world.shown_since = None

            def drain_main_thread(seconds: float) -> None:
                end = time.monotonic() + seconds
                while True:
                    while main.pending_work_count():
                        main.process_queue()
                    assert_shown_address_is_live()
                    if time.monotonic() >= end:
                        return
                    time.sleep(0.02)

            def run_ui_action(text: str, fn: Callable[[], Any]) -> None:
                world.record(text)
                started = time.monotonic()
                fn()
                took = time.monotonic() - started
                assert took < 0.4, f"UI waited {took:.2f} s for: {text}"

            def apply_settings(**kwargs: Any) -> None:
                changed = {key: value for key, value in kwargs.items() if cfg.get(f"mcp.{key}") != value}
                cfg.update({f"mcp.{key}": value for key, value in changed.items()})
                if changed:
                    keys = [f"mcp.{key}" for key in changed]
                    mod._on_config_changed(key=keys[0] if len(keys) == 1 else "", keys=keys)

            run_ui_action(f"start {cfg['mcp.tunnel_provider']} tunnel={cfg['mcp.tunnel_enabled']}", lambda: mod.start_background(services))
            for _ in range(rng.randint(2, 7)):
                drain_main_thread(rng.choice([0, 0.02, 0.1, 0.3, 0.8]))
                op = rng.choice(["tunnel", "tunnel", "provider", "provider", "port", "server", "both", "bulk"])
                if op == "tunnel":
                    enabled = not cfg["mcp.tunnel_enabled"]
                    run_ui_action(f"tunnel {enabled}", lambda: apply_settings(tunnel_enabled=enabled))
                elif op == "provider":
                    provider = rng.choice(list(BINARY))
                    run_ui_action(f"provider {provider}", lambda: apply_settings(tunnel_provider=provider))
                elif op == "port":
                    port = _free_port()
                    run_ui_action(f"port {port}", lambda: apply_settings(mcp_port=port))
                elif op == "server":
                    run_ui_action("toggle server", mod._action_toggle_server)
                elif op == "both":
                    provider, port = rng.choice(list(BINARY)), _free_port()
                    run_ui_action(f"provider {provider} port {port} tunnel on", lambda: apply_settings(tunnel_provider=provider, mcp_port=port, tunnel_enabled=True))
                else:
                    run_ui_action("save without changes", lambda: mod._on_config_changed(key="", keys=["mcp.host"]))
            ending = rng.choice(["stay", "stay", "off", "quit"])
            if ending == "off":
                run_ui_action("tunnel off", lambda: apply_settings(tunnel_enabled=False))
            if ending == "quit":
                run_ui_action("quit", mod._quit_stop_tunnel)
            world.record(f"ending {ending}")
            want_running = ending != "quit" and bool(cfg["mcp.tunnel_enabled"] and mcp.is_mcp_server_running())
            provider = cfg["mcp.tunnel_provider"]

            def end_state_error() -> str:
                live = world.running_programs()
                state, err, _hint = tm.classify_tunnel_status(tunnel, tunnel.mcp_public_url())
                cache = dict(mcp_ui._tested_provider_tunnel_urls)
                if not want_running:
                    if live:
                        return f"off, but still running: {live}"
                    if tunnel.mcp_public_url() or state != "stopped":
                        return f"off, but the status is {state} {err}"
                    if cache:
                        return f"off, but Settings still offers {cache}"
                    if reset.armed_file_exists() and world.off in ("ok", "slow"):
                        return "off, but the Funnel was not switched off"
                    return ""
                if len(live) > 1:
                    return f"{len(live)} programs run: {live}"
                if not live:
                    if state != "failed" or not err:
                        return f"no program runs and the status is {state} {err}"
                    return f"off, but Settings still offers {cache}" if cache else ""
                row = live[0]
                if row["name"] != BINARY[provider] or row["port"] != cfg["mcp.mcp_port"]:
                    return f"wrong program: {row}, wanted {provider} {cfg['mcp.mcp_port']}"
                if row["url"] is None:
                    return "" if state == "starting" else f"silent program, status {state}"
                if tunnel.mcp_public_url() != row["url"] + "/mcp":
                    return f"the program's address is {row['url']}, shown is {tunnel.mcp_public_url()} ({state} {err})"
                if cache != {provider: row["url"] + "/mcp"}:
                    return f"the program's address is {row['url']}, Settings offers {cache}"
                return ""

            # Settled: every running program has finished its planned steps, and there has been no complaint for 0.4 s.
            end = time.monotonic() + settle
            good_since = None
            while True:
                drain_main_thread(0.05)
                bad = end_state_error() or ("a program still has planned steps" if any(not row["steps_done"] for row in world.running_programs()) else "")
                if bad:
                    good_since = None
                else:
                    good_since = good_since or time.monotonic()
                    if time.monotonic() - good_since > 0.4:
                        break
                if time.monotonic() > end:
                    raise AssertionError(bad or "never settled")
            world.record(f"settled {tunnel.status.value} {tunnel.last_error}")
        finally:
            world.record(
                f"log {[(round(event['t'] - world.t0, 2), event['name'], event['pid'], event['ev'], event.get('url') or event.get('rc') or event.get('how') or '') for event in world.read_log()]}"
            )
            try:
                mod._stop_server()
            finally:
                if mod.tunnel is not None:
                    _REAL_STOP(mod.tunnel)
                for event in world.read_log():
                    if _process_is_running(event["pid"]):
                        try:
                            os.kill(event["pid"], signal.SIGKILL)
                        except OSError:
                            pass
                # A late Funnel reset would otherwise run the developer's own tailscale.
                # wa-warm-child-* threads belong to the app-wide child supervisor and never end.
                for thread in set(threading.enumerate()) - before:
                    if not thread.name.startswith("wa-warm-child"):
                        thread.join(5)
                mcp._current_module = None
                mcp_ui._tested_provider_tunnel_urls.clear()
                MainThread.install(prev[0], designated=prev[1], poke=prev[2])


SETTLE_SEC = 9


def _run_tunnel_orders(seeds: int | list[int], tmp_path: Path, *, settle: float = SETTLE_SEC, respect_env: bool = True) -> None:
    def one(run: OrderRun) -> None:
        folder = tmp_path / str(run.seed)
        folder.mkdir()
        run_order(run, folder, settle)

    run_orders(
        one,
        seeds,
        respect_env=respect_env,
        seed_env=TUNNEL_SEED_ENV,
        orders_env=TUNNEL_ORDERS_ENV,
        replay=".venv/bin/python -m pytest tests/mcp_server/test_tunnel_orders.py::test_tunnel_orders",
    )


def test_tunnel_orders(tmp_path: Path) -> None:
    _run_tunnel_orders(3, tmp_path)


@pytest.mark.parametrize(
    ("owner", "method", "old", "new", "seed", "noticed"),
    [
        (tm.TunnelManager, "stop", "self._pending_start = None", "return", 0, "off, but"),
        (tm.TunnelManager, "_retire_snippet_provider", "clear_tested_provider_tunnel_url(provider)", "pass", 0, "Settings still offers"),
        (mcp.McpModule, "_sync_tunnel", "if main.is_current():", "if False:", 2, "UI waited"),
        (tm.TunnelManager, "_spawn_process_unlocked", "if url and url != self._state.public_url:", "if url and not self._state.public_url:", 464, "shown"),
    ],
)
def test_planted_mistakes(owner: Any, method: str, old: str, new: str, seed: int, noticed: str, tmp_path: Path) -> None:
    with planted(owner, method, old, new):
        with pytest.raises(OrderFailure, match=noticed):
            _run_tunnel_orders([seed], tmp_path, settle=2, respect_env=False)
