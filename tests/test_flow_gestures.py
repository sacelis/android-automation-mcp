"""Gesture steps in flows: swipe, scroll, scroll_to_end, long_press, pinch, tap x/y."""

from __future__ import annotations

import base64
import json

import pytest

from android_automation import window
from android_automation.flows import actions
from android_automation.flows.actions import StepFailed
from android_automation.flows.inline import steps_to_flow
from android_automation.flows.models import FlowDef
from android_automation.flows.parser import validate_flow

class FakeDevice:
    """Records shell commands; `uinput` reports success unless told otherwise."""

    def __init__(self, uinput_out="uinput-rc=0\n", fail_on=None):
        self.cmds = []
        self.uinput_out = uinput_out
        self.fail_on = fail_on

    def shell(self, cmd, timeout=None):
        self.cmds.append(cmd)
        if self.fail_on and cmd.startswith(self.fail_on):
            raise RuntimeError("adb broke")
        return self.uinput_out if cmd.startswith("uinput ") else ""


def _stream(dev):
    """The JSON commands written to the temp file by the (mocked) shell."""
    echo = next(c for c in dev.cmds if c.startswith("echo "))
    raw = base64.b64decode(echo.split()[1])
    return [json.loads(line) for line in raw.decode().splitlines()]


@pytest.fixture
def dev(monkeypatch):
    d = FakeDevice()
    monkeypatch.setattr(actions, "_device", lambda: d)
    monkeypatch.setattr(actions, "get_viewport", lambda: {"x": 0, "y": 0, "w": 1000, "h": 2000})
    monkeypatch.setattr(actions, "get_display", lambda: {"w": 1000, "h": 2000, "rotation": 0})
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
    cmds = _stream(dev)
    reg = cmds[0]
    assert reg["command"] == "register" and reg["name"].startswith("aamcp-pinch-")
    # Axes are screen pixels: max = size - 1 (viewport 1000x2000).
    absinfo = {a["code"]: a["info"]["maximum"] for a in reg["abs_info"]}
    assert absinfo[53] == 999 and absinfo[54] == 1999 and absinfo[47] == 1
    injects = [c for c in cmds if c["command"] == "inject"]
    first, last = injects[0]["events"], injects[-1]["events"]
    triples = lambda e: [tuple(e[i:i + 3]) for i in range(0, len(e), 3)]
    # Two slots with distinct tracking ids go down together with BTN_TOUCH.
    assert (3, 47, 0) in triples(first) and (3, 47, 1) in triples(first)
    assert (3, 57, 1) in triples(first) and (3, 57, 2) in triples(first)
    assert (1, 330, 1) in triples(first)
    # Fingers end released: tracking id -1 on both slots, BTN_TOUCH up.
    assert triples(last).count((3, 57, -1)) == 2 and (1, 330, 0) in triples(last)
    # Every inject ends with SYN_REPORT, and the finger gap grows for `out`.
    assert all(i["events"][-3:] == [0, 0, 0] for i in injects)
    xs = [[t[2] for t in triples(i["events"]) if t[:2] == (3, 53)] for i in injects[1:-1]]
    assert xs[-1][1] - xs[-1][0] > xs[0][1] - xs[0][0] > 0
    assert any(c["command"] == "delay" for c in cmds)


def test_pinch_in_closes_fingers(dev):
    d = actions._pinch({"direction": "in"})
    assert d["to"] < d["from"]
    injects = [c for c in _stream(dev) if c["command"] == "inject"]
    left = [i["events"][i["events"].index(53) + 1] for i in injects[1:-1]]
    assert left[0] < left[-1]  # left finger moves toward the centre


def test_pinch_runs_uinput_on_temp_file_and_cleans_up(dev):
    actions._pinch({})
    assert dev.cmds[0].startswith("echo ") and dev.cmds[0].endswith(".json")
    path = dev.cmds[0].rsplit("> ", 1)[1]
    assert dev.cmds[1].startswith(f"uinput {path} ")
    assert dev.cmds[-1] == f"rm -f {path}"
    assert path.startswith("/data/local/tmp/aamcp-pinch-")


def test_pinch_device_name_is_unique_per_run(dev):
    actions._pinch({})
    first = _stream(dev)[0]["name"]
    dev.cmds.clear()
    actions._pinch({})
    assert _stream(dev)[0]["name"] != first


def test_pinch_fails_clearly_when_uinput_unavailable(monkeypatch):
    d = FakeDevice(uinput_out="/system/bin/sh: uinput: inaccessible or not found\nuinput-rc=127\n")
    monkeypatch.setattr(actions, "_device", lambda: d)
    monkeypatch.setattr(actions, "get_viewport", lambda: {"w": 1000, "h": 2000})
    monkeypatch.setattr(actions, "get_display", lambda: {"w": 1000, "h": 2000, "rotation": 0})
    with pytest.raises(StepFailed, match="uinput unavailable or failed"):
        actions._pinch({})
    assert d.cmds[-1].startswith("rm -f ")  # temp file still removed


def test_pinch_shell_error_is_step_failure_and_cleans_up(monkeypatch):
    d = FakeDevice(fail_on="uinput ")
    monkeypatch.setattr(actions, "_device", lambda: d)
    monkeypatch.setattr(actions, "get_viewport", lambda: {"w": 1000, "h": 2000})
    monkeypatch.setattr(actions, "get_display", lambda: {"w": 1000, "h": 2000, "rotation": 0})
    with pytest.raises(StepFailed, match="uinput failed"):
        actions._pinch({})
    assert d.cmds[-1].startswith("rm -f ")


def _touches(cmds):
    """The (x, y) points of the first inject, per slot."""
    events = next(c for c in cmds if c["command"] == "inject")["events"]
    triples = [tuple(events[i:i + 3]) for i in range(0, len(events), 3)]
    xs = [v for t, c, v in triples if (t, c) == (3, 53)]
    ys = [v for t, c, v in triples if (t, c) == (3, 54)]
    return list(zip(xs, ys))


def _maxima(cmds):
    info = {a["code"]: a["info"]["maximum"] for a in cmds[0]["abs_info"]}
    return info[53], info[54]


def test_pinch_axes_are_the_display_not_the_app_area(dev, monkeypatch):
    monkeypatch.setattr(actions, "get_display", lambda: {"w": 1080, "h": 1920, "rotation": 0})
    monkeypatch.setattr(actions, "get_viewport",
                        lambda: {"x": 0, "y": 128, "w": 1080, "h": 1729})
    actions._pinch({"x": 540, "y": 900})
    assert _maxima(_stream(dev)) == (1079, 1919)
    assert [y for _, y in _touches(_stream(dev))] == [900, 900]
    dev.cmds.clear()
    assert actions._pinch({})["y"] == 128 + 1729 // 2  # default centre: app area


# Screen (200, 300) on a 1080x1920 panel; the fingers are level on screen.
@pytest.mark.parametrize("rotation,screen,expected", [
    (90, (1920, 1080), lambda sx: (1079 - 300, sx)),
    (180, (1080, 1920), lambda sx: (1079 - sx, 1919 - 300)),
    (270, (1920, 1080), lambda sx: (300, 1919 - sx)),
])
def test_pinch_on_rotated_display_uses_natural_coordinates(
        dev, monkeypatch, rotation, screen, expected):
    monkeypatch.setattr(actions, "get_display",
                        lambda: {"w": screen[0], "h": screen[1], "rotation": rotation})
    d = actions._pinch({"x": 200, "y": 300})
    cmds = _stream(dev)
    assert (d["x"], d["y"]) == (200, 300)  # reported as the caller gave them
    assert _maxima(cmds) == (1079, 1919)
    half = d["from"] // 2
    assert _touches(cmds) == [expected(200 - half), expected(200 + half)]


@pytest.mark.parametrize("dump,size,expected", [
    ("  init=1080x1920 420dpi cur=1920x1080 app=1794x1080\n"
     "  overrideConfig={ mDisplayRotation=ROTATION_90 }\n", "", (1920, 1080, 90)),
    ("  init=1440x2560 560dpi base=1080x1920 cur=1080x1920\n"
     "  mDisplayRotation=ROTATION_0\n", "", (1080, 1920, 0)),
    ("", "Physical size: 1440x2560\nOverride size: 1080x1920\n", (1080, 1920, 0)),
])
def test_get_display(monkeypatch, dump, size, expected):
    class Dev:
        def shell(self, cmd, timeout=None):
            return dump if cmd.startswith("dumpsys") else size

    monkeypatch.setattr(window, "get_device", Dev)
    d = window.get_display()
    assert (d["w"], d["h"], d["rotation"]) == expected


def test_pinch_fails_without_a_display_size(dev, monkeypatch):
    monkeypatch.setattr(actions, "get_display", lambda: None)
    with pytest.raises(StepFailed, match="display size"):
        actions._pinch({})
    assert dev.cmds == []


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
