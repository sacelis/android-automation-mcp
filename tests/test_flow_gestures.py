"""Gesture steps in flows: swipe, scroll, scroll_to_end, long_press, pinch, tap x/y."""

from __future__ import annotations

import pytest

from android_automation.flows import actions
from android_automation.flows.actions import StepFailed
from android_automation.flows.inline import steps_to_flow
from android_automation.flows.models import FlowDef
from android_automation.flows.parser import validate_flow

GETEVENT = """add device 1: /dev/input/event3
  name:     "virtio_input_multi_touch_1"
  events:
    ABS (0003): 002f  : value 0, min 0, max 9, fuzz 0, flat 0, resolution 0
                0035  : value 0, min 0, max 32767, fuzz 0, flat 0, resolution 0
                0036  : value 0, min 0, max 32767, fuzz 0, flat 0, resolution 0
"""


class FakeDevice:
    def __init__(self):
        self.cmds = []

    def shell(self, cmd, timeout=None):
        self.cmds.append(cmd)
        return GETEVENT if cmd.startswith("getevent") else ""


@pytest.fixture
def dev(monkeypatch):
    d = FakeDevice()
    monkeypatch.setattr(actions, "_device", lambda: d)
    monkeypatch.setattr(actions, "get_viewport", lambda: {"x": 0, "y": 0, "w": 1000, "h": 2000})
    return d


def _flow(*steps):
    return validate_flow(FlowDef(name="g", steps=list(steps)))


def test_new_steps_validate():
    assert _flow({"swipe": {"direction": "left"}}, {"swipe": {"x1": 1, "y1": 2, "x2": 3, "y2": 4}},
                 {"scroll": {"direction": "up"}}, {"scroll_to_end": {}},
                 {"long_press": {"label": "A"}}, {"long_press": {"x": 1, "y": 2}},
                 {"pinch": {"direction": "in"}}, {"tap": {"x": 5, "y": 6}}) == []


@pytest.mark.parametrize("step", [
    {"swipe": {}}, {"swipe": {"direction": "sideways"}}, {"scroll": {"direction": "x"}},
    {"long_press": {}}, {"pinch": {"direction": "up"}}, {"tap": {"x": 1}},
])
def test_bad_gesture_steps_are_rejected(step):
    assert _flow(step)


def test_shorthands():
    flow, errors = steps_to_flow([{"swipe": "left"}, {"scroll": "down"}, {"long_press": "Row A"}])
    assert errors == []
    assert flow.steps[0] == {"swipe": {"direction": "left"}}
    assert flow.steps[2] == {"long_press": {"label": "Row A"}}


def test_swipe_direction_is_finger_direction(dev):
    d = actions._swipe({"direction": "left"})
    assert d["x1"] > d["x2"] and d["y1"] == d["y2"]
    assert dev.cmds[-1].startswith("input swipe")


def test_swipe_points_and_long_press_coords(dev):
    actions._swipe({"x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration_ms": 50})
    assert dev.cmds[-1] == "input swipe 1 2 3 4 50"
    actions._long_press(None, 10, 20, 700)
    assert dev.cmds[-1] == "input swipe 10 20 10 20 700"


def test_tap_xy(dev):
    actions._tap_xy(7, 8)
    assert dev.cmds[-1] == "input tap 7 8"


def test_pinch_out_spreads_fingers(dev):
    d = actions._pinch({"direction": "out"})
    assert d["to"] > d["from"]
    script = dev.cmds[-1]
    assert script.count("sendevent /dev/input/event3 3 57 100") == 1
    assert "3 57 4294967295" in script


def test_pinch_in_closes_fingers(dev):
    assert actions._pinch({"direction": "in"})["to"] < actions._pinch({"direction": "in"})["from"]


def test_pinch_without_touch_device(monkeypatch):
    class Bare(FakeDevice):
        def shell(self, cmd, timeout=None):
            return ""
    monkeypatch.setattr(actions, "_device", lambda: Bare())
    monkeypatch.setattr(actions, "get_viewport", lambda: {"w": 1000, "h": 2000})
    with pytest.raises(StepFailed, match="multi-touch"):
        actions._pinch({})


def test_scroll_to_end_stops_when_nothing_moves(monkeypatch):
    calls = []

    def fake_scroll(**kw):
        calls.append(kw)
        kw["post_xml_out"].append("<same/>")
        return {"contentMoved": False}

    monkeypatch.setattr(actions, "_snapshot", lambda: "<same/>")
    monkeypatch.setattr(actions, "get_viewport", lambda: {})
    monkeypatch.setattr(actions.analysis, "perform_scroll", fake_scroll)
    d = actions._scroll_to_end("down", 15)
    assert d["reached_end"] and d["scrolls"] == 2


def test_pinch_retries_with_su_on_permission_denied(monkeypatch):
    class Denied(FakeDevice):
        def shell(self, cmd, timeout=None):
            self.cmds.append(cmd)
            if cmd.startswith("getevent"):
                return GETEVENT
            return "sendevent: /dev/input/event3: Permission denied" if not cmd.startswith("su") else ""
    d = Denied()
    monkeypatch.setattr(actions, "_device", lambda: d)
    monkeypatch.setattr(actions, "get_viewport", lambda: {"w": 1000, "h": 2000})
    actions._pinch({})
    assert d.cmds[-1].startswith("su 0 sh -c '")


def test_pinch_fails_clearly_when_sendevent_denied_even_as_root(monkeypatch):
    class Denied(FakeDevice):
        def shell(self, cmd, timeout=None):
            return GETEVENT if cmd.startswith("getevent") else "Permission denied"
    monkeypatch.setattr(actions, "_device", lambda: Denied())
    monkeypatch.setattr(actions, "get_viewport", lambda: {"w": 1000, "h": 2000})
    with pytest.raises(StepFailed, match="root needed"):
        actions._pinch({})
