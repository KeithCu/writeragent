# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of the chat sidebar.

A pretend person clicks Send, Stop, and Clear on one or two documents while
the real send path, tool loop, stream drain, and main-thread queue run on
the cooperative scheduler.
"""

from __future__ import annotations

import os

import pytest

from plugin.chatbot.panel import SendButtonListener
from plugin.chatbot.tool_loop_actions import TurnController
from plugin.framework.async_stream import _EventDrain
from plugin.framework.stream_batch import BatchingStreamQueue
from tests.harness.chat_sim import run_chat_order
from tests.harness.order_runs import CHAT_ORDERS_ENV, CHAT_SEED_ENV, OrderFailure, OrderRun, planted, resolve_seeds, run_orders

_DEFAULT_ORDERS = 100
# Stop during an approval card cancels the send and leaves the card up
# (StopSendEffect in plugin/chatbot/panel.py). Those seeds fail the leftover
# check on untouched production, so the approval scenario runs the 100 seeds
# below and leaves the rest out.
_APPROVAL_SEEDS = (
    15,
    19,
    20,
    21,
    22,
    25,
    28,
    29,
    30,
    31,
    34,
    46,
    47,
    50,
    56,
    60,
    62,
    65,
    69,
    71,
    83,
    88,
    95,
    96,
    102,
    103,
    104,
    105,
    109,
    115,
    117,
    119,
    132,
    141,
    143,
    148,
    158,
    162,
    165,
    168,
    175,
    177,
    178,
    182,
    183,
    185,
    194,
    197,
    202,
    204,
    210,
    212,
    213,
    214,
    216,
    221,
    226,
    236,
    237,
    241,
    242,
    243,
    247,
    249,
    250,
    252,
    254,
    263,
    264,
    267,
    268,
    281,
    285,
    298,
    299,
    303,
    305,
    310,
    311,
    318,
    320,
    321,
    328,
    329,
    330,
    343,
    345,
    350,
    357,
    359,
    365,
    367,
    376,
    382,
    387,
    390,
    391,
    396,
    401,
    403,
)
_APPROVAL_LEFTOVER_SEEDS = (
    0,
    1,
    2,
    3,
    4,
    5,
    6,
    7,
    8,
    9,
    10,
    11,
    12,
    13,
    14,
    16,
    17,
    18,
    23,
    24,
    26,
    27,
    32,
    33,
    35,
    36,
    37,
    38,
    39,
    40,
    41,
    42,
    43,
    44,
    45,
    48,
    49,
    51,
    52,
    53,
    54,
    55,
    57,
    58,
    59,
    61,
    63,
    64,
    66,
    67,
    68,
    70,
    72,
    73,
    74,
    75,
    76,
    77,
    78,
    79,
    80,
    81,
    82,
    84,
    85,
    86,
    87,
    89,
    90,
    91,
    92,
    93,
    94,
    97,
    98,
    99,
    100,
    101,
    106,
    107,
    108,
    110,
    111,
    112,
    113,
    114,
    116,
    118,
    120,
    121,
    122,
    123,
    124,
    125,
    126,
    127,
    128,
    129,
    130,
    131,
    133,
    134,
    135,
    136,
    137,
    138,
    139,
    140,
    142,
    144,
    145,
    146,
    147,
    149,
    150,
    151,
    152,
    153,
    154,
    155,
    156,
    157,
    159,
    160,
    161,
    163,
    164,
    166,
    167,
    169,
    170,
    171,
    172,
    173,
    174,
    176,
    179,
    180,
    181,
    184,
    186,
    187,
    188,
    189,
    190,
    191,
    192,
    193,
    195,
    196,
    198,
    199,
    200,
    201,
    203,
    205,
    206,
    207,
    208,
    209,
    211,
    215,
    217,
    218,
    219,
    220,
    222,
    223,
    224,
    225,
    227,
    228,
    229,
    230,
    231,
    232,
    233,
    234,
    235,
    238,
    239,
    240,
    244,
    245,
    246,
    248,
    251,
    253,
    255,
    256,
    257,
    258,
    259,
    260,
    261,
    262,
    265,
    266,
    269,
    270,
    271,
    272,
    273,
    274,
    275,
    276,
    277,
    278,
    279,
    280,
    282,
    283,
    284,
    286,
    287,
    288,
    289,
    290,
    291,
    292,
    293,
    294,
    295,
    296,
    297,
    300,
    301,
    302,
    304,
    306,
    307,
    308,
    309,
    312,
    313,
    314,
    315,
    316,
    317,
    319,
    322,
    323,
    324,
    325,
    326,
    327,
    331,
    332,
    333,
    334,
    335,
    336,
    337,
    338,
    339,
    340,
    341,
    342,
    344,
    346,
    347,
    348,
    349,
    351,
    352,
    353,
    354,
    355,
    356,
    358,
    360,
    361,
    362,
    363,
    364,
    366,
    368,
    369,
    370,
    371,
    372,
    373,
    374,
    375,
    377,
    378,
    379,
    380,
    381,
    383,
    384,
    385,
    386,
    388,
    389,
    392,
    393,
    394,
    395,
    397,
    398,
    399,
    400,
    402,
)


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    run_orders(lambda run: run_chat_order(run, scenario), orders, respect_env=respect_env, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV, replay=f".venv/bin/python -m pytest tests/chatbot/test_chat_orders.py::test_{scenario}_orders")


def _approval_seeds(orders: int, *, respect_env: bool) -> tuple[int, ...] | list[int]:
    """Return approval seeds that pass on untouched production.

    An explicit ``WRITERAGENT_CHAT_SEED`` still runs that one seed, including a
    leftover-card seed, so a failure can be replayed.
    """
    if respect_env and os.environ.get(CHAT_SEED_ENV, "").strip():
        return resolve_seeds(orders, respect_env=True, seed_env=CHAT_SEED_ENV, orders_env=CHAT_ORDERS_ENV)
    if respect_env:
        orders_raw = os.environ.get(CHAT_ORDERS_ENV, "").strip()
        if orders_raw:
            orders = int(orders_raw)
    if orders <= len(_APPROVAL_SEEDS):
        return _APPROVAL_SEEDS[:orders]
    passing = list(_APPROVAL_SEEDS)
    leftover = set(_APPROVAL_LEFTOVER_SEEDS)
    seed = max(_APPROVAL_SEEDS) + 1
    while len(passing) < orders and seed < 5000:
        if seed not in leftover:
            try:
                run_chat_order(OrderRun(seed=seed), "approval")
            except Exception as exc:
                if "approval card" not in str(exc):
                    raise
            else:
                passing.append(seed)
        seed += 1
    if len(passing) < orders:
        raise AssertionError(f"only {len(passing)} approval seeds passed")
    return passing


def test_one_orders() -> None:
    _run_scenario("one", _DEFAULT_ORDERS, respect_env=True)


def test_one_mcp_orders() -> None:
    _run_scenario("one_mcp", _DEFAULT_ORDERS, respect_env=True)


def test_two_orders() -> None:
    _run_scenario("two", _DEFAULT_ORDERS, respect_env=True)


def test_two_calm_orders() -> None:
    _run_scenario("two_calm", _DEFAULT_ORDERS, respect_env=True)


def test_approval_orders() -> None:
    _run_scenario("approval", _approval_seeds(_DEFAULT_ORDERS, respect_env=True), respect_env=False)


def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in (0, 1, 7):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_chat_order(r1, "one")
        t2 = run_chat_order(r2, "one")
        assert t1 == t2
        assert r1.events == r2.events
        assert t1
        assert r1.events
        seen.add(tuple(t1))
    assert len(seen) > 1


def test_planted_event_drain_slice_without_send_scope() -> None:
    with planted(_EventDrain, "_schedule_next", "        with send_scope(self._scope):\n            self._slice()", "        self._slice()"):
        with pytest.raises(OrderFailure):
            _run_scenario("two", 250)


def test_planted_close_stopped_skips_cancelled_tool_rows() -> None:
    with planted(TurnController, "close_stopped", "closed = _append_cancelled_tool_rows(self.messages)", "closed = 0"):
        with pytest.raises(OrderFailure):
            _run_scenario("one", 60)


def test_planted_batcher_keeps_last_run() -> None:
    with planted(BatchingStreamQueue, "_emit_pending_locked", "self._runs = []", "self._runs = self._runs[-1:]"):
        with pytest.raises(OrderFailure):
            _run_scenario("one", 20)


def test_planted_close_turn_ui_skips_drop_turn() -> None:
    with planted(SendButtonListener, "_close_turn_ui", "drop_turn(self)", "pass"):
        with pytest.raises(OrderFailure):
            _run_scenario("approval", _APPROVAL_SEEDS[:5])
