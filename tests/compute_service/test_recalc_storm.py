# WriterAgent - Recalc Storm Test for Python Compute Service
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Many sheets recalculate at once on the real compute service, with the traffic Collabora sends.

Each document sends its cells first in, first out: at most 8 at a time when its cells are isolated,
one at a time when they share a session, a new connection per cell and no second try. Collabora keeps
an HTTP 200 answer, errors included, until the cell's code or data changes; anything else is an error
it asks for again at a later recalculation.

Most cells sleep instead of computing, so the length of the queue doesn't depend on the machine.
For a bigger storm: ``WRITERAGENT_STORM_DOCS=40 WRITERAGENT_STORM_CELLS=8`` (cells per document) with
``--timeout=120``. The number of documents sets how long a cell waits: at 40, longer than the 30 s limit for
reading a request body. With many more documents or cells, some cells run out of their own 60 s.
"""

from __future__ import annotations

import json
import os
import threading
from collections import Counter
from collections.abc import Iterator

import pytest

from scripts.benchmark_compute_service import (
    HealthMonitor,
    ManagedBenchmarkServer,
    RequestResponse,
    execute_request_detail,
)
from tests.compute_service.multipart_encode import encode_multipart_execute

_WORKERS = 2
_IN_FLIGHT = 8  # wsd/DocumentBroker.cpp: MAX_PYTHON_COMPUTE_IN_FLIGHT
_DOCS = int(os.environ.get("WRITERAGENT_STORM_DOCS", "10"))
_CELLS = int(os.environ.get("WRITERAGENT_STORM_CELLS", "10"))
_SHARED_DOCS = 4
_SHARED_CELLS = 30
_CELL_SEC = 0.25
_HEALTH_LIMIT_MS = 2000.0  # the Dockerfile's health check gives up after 2 s

_ISOLATED = "import time\ntime.sleep({sec})\nresult = sum(row[0] for row in data.values) + {i}\n"
# A running total: a lost, doubled or reordered cell of the document changes every value after it.
_SHARED = "try:\n    total += {i}\nexcept NameError:\n    total = {i}\nresult = total + data.values[0][0]\n"


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    with ManagedBenchmarkServer(workers=_WORKERS) as url:
        for _ in range(_WORKERS):
            assert _send(url, "1 + 1").success
        yield url


def _send(base_url: str, code: str, data: list[list[float]] | None = None, *, session_id: str | None = None, timeout_ms: int = 60_000) -> RequestResponse:
    raw = None if data is None else json.dumps(data).encode()
    content_type, body = encode_multipart_execute({"id": "py-1", "timeout_ms": timeout_ms}, raw, code=code)
    url = f"{base_url}/v1/execute" + (f"?session_id={session_id}" if session_id else "")
    return execute_request_detail(url, body, timeout=timeout_ms / 1000 + 5, content_type=content_type)


def _run_all(threads: list[threading.Thread]) -> None:
    for t in threads:
        t.start()
    for t in threads:
        t.join()


@pytest.mark.slow
@pytest.mark.integration
def test_storm_answers_every_cell_and_health_stays_up(base_url: str) -> None:
    """More cells wait than the service has listener threads: every value is right and /health still answers in time."""
    seen: Counter[str] = Counter()
    lock = threading.Lock()

    def _check(resp: RequestResponse, want: float) -> None:
        got = resp.data.get("result") if resp.success and resp.data else None
        with lock:
            seen["right" if got == want else f"HTTP {resp.status_code}, wanted {want}: {resp.data or resp.error}"] += 1

    def _isolated(doc: int, cells: Iterator[int]) -> None:
        while True:
            with lock:
                i = next(cells, None)
            if i is None:
                return
            _check(_send(base_url, _ISOLATED.format(sec=_CELL_SEC, i=i), [[doc], [i]]), doc + 2 * i)

    def _shared(doc: int) -> None:
        total = 0
        for i in range(1, _SHARED_CELLS + 1):
            total += i
            _check(_send(base_url, _SHARED.format(i=i), [[doc]], session_id=f"storm-{doc}"), total + doc)

    threads = [threading.Thread(target=_shared, args=(doc,), daemon=True) for doc in range(_SHARED_DOCS)]
    for doc in range(_DOCS):
        cells = iter(range(_CELLS))
        threads += [threading.Thread(target=_isolated, args=(doc, cells), daemon=True) for _ in range(_IN_FLIGHT)]

    health = HealthMonitor(base_url, interval_sec=0.1)
    health.start()
    try:
        _run_all(threads)
    finally:
        health.stop()

    assert seen == {"right": _DOCS * _CELLS + _SHARED_DOCS * _SHARED_CELLS}
    assert health.probes_total > 0 and not health.failures
    assert health.max_ms < _HEALTH_LIMIT_MS


@pytest.mark.slow
@pytest.mark.integration
def test_overloaded_cells_fail_for_now_only_and_the_service_recovers(base_url: str) -> None:
    """Cells that can't finish in time because of the queue never get an answer Collabora would keep."""
    seen: Counter[int] = Counter()
    wrong: list[object] = []
    lock = threading.Lock()

    def _one(i: int) -> None:
        # The second round starts 3.2 s in: 2.8 s are left, rounded up to a 3 s limit. Enough to start this cell, too little to finish it.
        resp = _send(base_url, _ISOLATED.format(sec=3.2, i=i), [[i]], timeout_ms=6000)
        with lock:
            seen[resp.status_code] += 1
            if not resp.success and resp.status_code not in (503, 504):
                wrong.append(resp.data or resp.error)

    _run_all([threading.Thread(target=_one, args=(i,), daemon=True) for i in range(12)])
    assert sum(seen.values()) == 12
    assert not wrong
    assert seen[200] and seen[504], seen

    after = _send(base_url, _ISOLATED.format(sec=0, i=1), [[1]])
    assert after.success and after.data and after.data["result"] == 2
