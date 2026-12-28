# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for calibration and Calc close helpers in test_sidebar_clicks_uno.py."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
import pytest

from tests.chatbot import test_sidebar_clicks_uno as sc


class _FakeControl:
    def __init__(self, name: str, rect: tuple[int, int, int, int], focus_state: dict[str, str]) -> None:
        self.name = name
        self.rect = rect
        self._focus_state = focus_state
        self.text = ""

    def getAccessibleContext(self) -> Any:
        x, y, w, h = self.rect
        return SimpleNamespace(
            getLocationOnScreen=lambda: SimpleNamespace(X=x, Y=y),
            getSize=lambda: SimpleNamespace(Width=w, Height=h),
        )

    def getText(self) -> str:
        return self.text

    def setText(self, value: str) -> None:
        self.text = value

    def setFocus(self) -> None:
        self._focus_state["focused"] = self.name


def _install_fake_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace ``sc.time`` with a virtual clock so deadline loops do not busy-wait."""
    clock = {"t": 0.0}
    monkeypatch.setattr(
        sc,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock["t"],
            sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
        ),
    )


def _make_calibration_rig(
    monkeypatch: pytest.MonkeyPatch,
    *,
    true_y_offset: int,
    initial_focus: str = "other",
) -> tuple[dict[str, Any], list[tuple[int, int]]]:
    """Simulate a sidebar where misses onto gaps leave keyboard focus unchanged."""
    focus_state = {"focused": initial_focus}
    clicks: list[tuple[int, int]] = []
    # Geometry matches the live Xvfb run: tall Ask box above a 24 px Send button.
    query = _FakeControl("query", (790, 823, 280, 48), focus_state)
    send = _FakeControl("send", (790, 878, 85, 24), focus_state)
    qx, qy, qw, qh = query.rect
    screen_top = qy + true_y_offset
    screen_bottom = screen_top + qh

    def fake_click(x: int, y: int) -> None:
        clicks.append((x, y))
        if qx <= x < qx + qw and screen_top <= y < screen_bottom:
            focus_state["focused"] = "query"
        # Clicking a disabled button or gap below Ask leaves focus unchanged.

    def fake_xdotool(*args: str) -> None:
        if args[0] == "type" and focus_state["focused"] == "query":
            query.text += args[-1]
        elif args[0] == "key" and focus_state["focused"] == "query":
            query.text = ""

    monkeypatch.setattr(sc, "_click_point", fake_click)
    monkeypatch.setattr(sc, "_xdotool", fake_xdotool)
    _install_fake_clock(monkeypatch)
    return {"query": query, "send": send}, clicks


def test_calibrate_y_offset_prefers_zero_on_screen_coords(monkeypatch: pytest.MonkeyPatch) -> None:
    controls, clicks = _make_calibration_rig(monkeypatch, true_y_offset=0)
    qx, qy, qw, qh = controls["query"].rect
    assert sc._calibrate_y_offset(controls) == 0
    assert clicks
    assert all(qx <= x < qx + qw and qy <= y < qy + qh for x, y in clicks)


def test_calibrate_y_offset_rejects_stale_focus_for_offset_21(monkeypatch: pytest.MonkeyPatch) -> None:
    controls, _clicks = _make_calibration_rig(monkeypatch, true_y_offset=0)
    # Even if +21 is probed first, defocusing before the bottom edge rejects it.
    monkeypatch.setattr(sc, "_CALIBRATION_OFFSETS", (21, 0))
    assert sc._calibrate_y_offset(controls) == 0


def test_calibrate_y_offset_detects_real_titlebar_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    controls, _clicks = _make_calibration_rig(monkeypatch, true_y_offset=21, initial_focus="query")
    assert sc._calibrate_y_offset(controls) == 21


def test_close_calc_via_uno_clears_modified_before_closing(monkeypatch: pytest.MonkeyPatch) -> None:
    calc_state = {"modified": True, "open": True}
    calc_frame = object()

    class _FakeCalcDoc:
        def setModified(self, value: bool) -> None:
            calc_state["modified"] = value

        def getCurrentController(self) -> Any:
            return SimpleNamespace(getFrame=lambda: calc_frame)

    class _FakeDispatchHelper:
        def executeDispatch(self, frame: Any, url: str, target: str, flags: int, args: tuple[Any, ...]) -> None:
            assert calc_state["modified"] is False, "Calc must be unmodified before .uno:CloseDoc"
            calc_state["open"] = False

    class _FakeDesktop:
        def setActiveFrame(self, frame: Any) -> None:
            pass

    class _FakeWin:
        def toFront(self) -> None:
            pass

    writer_frame = SimpleNamespace(getContainerWindow=lambda: _FakeWin())

    class _FakeWriterDoc:
        def getCurrentController(self) -> Any:
            return SimpleNamespace(getFrame=lambda: writer_frame)

    smgr = SimpleNamespace(createInstanceWithContext=lambda _name, _ctx: _FakeDispatchHelper())
    ctx = SimpleNamespace(getServiceManager=lambda: smgr)

    monkeypatch.setattr(sc, "find_calc_component", lambda _ctx: object() if calc_state["open"] else None)
    monkeypatch.setattr(sc, "desktop_from_ctx", lambda _ctx: _FakeDesktop())
    _install_fake_clock(monkeypatch)

    sc._close_calc_via_uno(ctx, _FakeCalcDoc(), _FakeWriterDoc())

    assert calc_state == {"modified": False, "open": False}
