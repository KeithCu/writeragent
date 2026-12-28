# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Pretend cloudflared, bore, ngrok and tailscale.

Opens no connection. Prints lines from the plan in this directory and appends
JSON events to ``log``. The test copies this file to those four names on PATH.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from typing import Any

HERE = os.path.dirname(os.path.abspath(sys.argv[0]))
NAME = os.path.basename(sys.argv[0])
ARGS = sys.argv[1:]
# ngrok and bore print the public address on stdout; cloudflared and tailscale use stderr.
_STDOUT_NAMES = frozenset({"ngrok", "bore"})
_ADDRESS_TEMPLATES = {
    "cloudflared": "https://%s.trycloudflare.com",
    "bore": "%s.bore.test:4242",
    "ngrok": "https://%s.ngrok.test",
    "tailscale": "https://%s.ts.net",
}


def append_log(event: str, **fields: Any) -> None:
    """Append one JSON line. Concurrent copies share the same log file."""
    line = json.dumps(dict(t=time.monotonic(), pid=os.getpid(), name=NAME, ev=event, **fields)) + "\n"
    fd = os.open(os.path.join(HERE, "log"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    os.write(fd, line.encode())
    os.close(fd)


def write_output(data: bytes) -> None:
    os.write(1 if NAME in _STDOUT_NAMES else 2, data)


def address_line(url: str) -> str:
    if NAME == "cloudflared":
        return "2026-12-28T00:00:00Z INF |  %s  |\n" % url
    if NAME == "bore":
        return "INFO bore_cli::client: listening at %s\n" % url
    if NAME == "ngrok":
        return json.dumps({"lvl": "info", "msg": "started tunnel", "url": url}) + "\n"
    return "Available on the internet:\n\n%s/\n|-- proxy http://127.0.0.1:1\n" % url


def public_address(run: int, index: int) -> str:
    host = "h%d-%d" % (run, index)
    return _ADDRESS_TEMPLATES[NAME] % host


def logged_address(url: str) -> str:
    return url if "://" in url else "http://" + url


def local_port_from_args(args: list[str]) -> int | None:
    """Port from the first argument whose last colon-separated piece is digits."""
    for arg in args:
        tail = arg.rsplit(":", 1)[-1]
        if tail.isdigit():
            return int("".join(char for char in tail if char.isdigit()))
    return None


def claim_run_index() -> int:
    """Each start takes the next unused ``run.N`` file so reconnects get a new plan."""
    run = 0
    while True:
        try:
            os.close(os.open(os.path.join(HERE, "run.%d" % run), os.O_CREAT | os.O_EXCL))
            return run
        except FileExistsError:
            run += 1


def on_term(*_args: object) -> None:
    append_log("term")
    os._exit(0)


def run_version(plan: dict[str, Any]) -> None:
    how = plan["version"].get(NAME, "ok")
    if how == "hang":
        time.sleep(60)
    if how == "slow":
        time.sleep(0.4)
    print("%s 1.0" % NAME)
    sys.exit(3 if how == "fails" else 0)


def run_funnel_off(plan: dict[str, Any]) -> None:
    how = plan["off"]
    append_log("off_asked", how=how)
    if how == "hang":
        time.sleep(60)
    if how == "slow":
        time.sleep(0.3)
    if how == "fails":
        sys.exit(1)
    append_log("off_done")
    sys.exit(0)


def run_steps(steps: list[list[Any]], run: int) -> None:
    for step in steps:
        what, *arg = step
        if what == "sleep":
            time.sleep(arg[0])
        elif what == "url":
            url = public_address(run, arg[0])
            write_output(address_line(url).encode())
            append_log("url", url=logged_address(url))
        elif what == "text":
            write_output(arg[0].encode())
        elif what == "bytes":
            write_output(bytes(arg[0]) * arg[1])
        elif what == "halves":
            url = public_address(run, arg[0])
            data = address_line(url).encode()
            cut = len(data) // 2
            write_output(data[:cut])
            time.sleep(0.1)
            write_output(data[cut:])
            append_log("url", url=logged_address(url))
        elif what == "deaf":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        elif what == "close":
            os.close(1)
            os.close(2)
        elif what == "helper":
            if os.fork() == 0:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                append_log("helper")
                time.sleep(60)
                os._exit(0)
        elif what == "exit":
            append_log("exit", rc=arg[0])
            os._exit(arg[0])
    while True:
        time.sleep(60)


def main() -> None:
    with open(os.path.join(HERE, "plan"), encoding="utf-8") as handle:
        plan = json.load(handle)
    if ARGS[0] in ("--version", "version"):
        run_version(plan)
    if ARGS[-1] == "off":
        run_funnel_off(plan)

    run = claim_run_index()
    port = local_port_from_args(ARGS)
    steps = plan["runs"][run % len(plan["runs"])]
    signal.signal(signal.SIGTERM, on_term)
    append_log("start", run=run, port=port, steps=steps)
    run_steps(steps, run)


if __name__ == "__main__":
    main()
