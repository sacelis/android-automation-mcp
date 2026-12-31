"""#35: `act` fails fast on a missing label; saved flows keep self-healing.

The list, dumps and swipes are faked: no device is touched.
"""

from __future__ import annotations

import json
import time

import pytest

from android_automation import analysis, resolver, tools
from android_automation import view_tree as vt
from android_automation.flows import actions, engine
from android_automation.flows.inline import fail_fast


def _xml(label):
    return ("<?xml version='1.0'?><hierarchy><node text='%s' content-desc='' "
            "class='android.widget.TextView' clickable='true' "
            "bounds='[0,0][100,50]' resource-id=''/></hierarchy>" % label)


@pytest.fixture
def dev(monkeypatch, tmp_path):
    st = {"dumps": 0, "swipes": 0, "taps": 0, "described": []}

    def dump():
        st["dumps"] += 1
        return _xml("Home")

    class Device:
        def shell(self, cmd, **kw):
            if cmd.startswith("input tap"):
                st["taps"] += 1
            return ""

    def swipe(direction, pre_xml=None, viewport=None, post_xml_out=None, **kw):
        st["swipes"] += 1
        if post_xml_out is not None:
            post_xml_out.append(dump())
        return {"scrolled": True, "direction": direction}

    def describe(xml_str=None, **kw):
        st["described"].append(xml_str)
        if xml_str is None:
            dump()
        return "**Screen:** Home"

    for mod in (resolver, actions, vt):
        monkeypatch.setattr(mod, "get_view_xml", dump)
    monkeypatch.setattr(actions, "_device", lambda: Device())
    monkeypatch.setattr(actions, "get_viewport", lambda: {"x": 0, "y": 0, "w": 100, "h": 200})
    monkeypatch.setattr(analysis, "perform_scroll", swipe)
    monkeypatch.setattr(analysis, "describe_screen", describe)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return st


def _act(steps, **kw):
    return json.loads(tools.handle_act({"steps": steps, **kw})[0].text)


@pytest.mark.parametrize("mode", ["summary", "none"])
def test_missing_label_costs_one_dump_and_no_swipe(dev, mode):
    out = _act([{"tap_text": "Nope"}], return_screen=mode)
    assert out["status"] == "failed"
    assert out["screen"] == "**Screen:** Home"
    assert (dev["dumps"], dev["swipes"], dev["taps"]) == (1, 0, 0)
    assert dev["described"] == [_xml("Home")]  # the failing step's tree


@pytest.mark.parametrize("step", [{"long_press": "Nope"}, {"tap_any": {"labels": ["Nope"]}}])
def test_other_tap_lookups_reuse_their_tree(dev, step):
    assert _act([step])["status"] == "failed"
    assert (dev["dumps"], dev["swipes"]) == (1, 0)


def test_tree_mode_reuses_the_failed_tree(dev):
    assert "Home" in _act([{"tap_text": "Nope"}], return_screen="tree")["screen"]
    assert dev["dumps"] == 1


def test_screen_is_dumped_again_when_a_later_step_ran(dev):
    out = _act([{"tap_text": "Nope"}, {"tap": {"x": 1, "y": 1}}], stop_on_failure=False)
    assert out["failed"] == [0]
    assert dev["described"] == [None]


def test_screen_is_dumped_again_after_fallbacks_ran(dev):
    _act([{"tap_text": "Nope", "self_heal": True}])
    assert dev["swipes"] > 0
    assert dev["described"] == [None]


def test_self_heal_true_opts_in_to_scrolling(dev):
    _act([{"tap_text": "Nope", "self_heal": True}])
    assert dev["swipes"] > 0


def test_explicit_fallbacks_still_run(dev):
    _act([{"tap_text": "Nope", "fallbacks": [{"type": "scroll_to", "label": "Nope"}]}])
    assert dev["swipes"] > 0


@pytest.mark.parametrize("block", [
    lambda s: {"if": {"element": "Home", "then": [s]}},
    lambda s: {"repeat": {"times": 1, "do": [s]}},
    lambda s: {"retry": {"times": 2, "do": [s]}},
])
def test_nested_steps_fail_fast_and_can_opt_in(dev, block):
    missing = {"tap": {"label": "Nope"}}
    assert _act([block(missing)])["status"] == "failed"
    assert dev["swipes"] == 0
    _act([block({**missing, "self_heal": True})])
    assert dev["swipes"] > 0


def test_assert_keeps_its_one_retry(dev):
    assert _act([{"assert": "Nope"}])["status"] == "failed"
    assert dev["dumps"] == 3  # the check, the retry, and a fresh screen
    assert dev["swipes"] == 0


def test_explicit_self_heal_false_wins_on_assert(dev):
    _act([{"assert": "Nope", "self_heal": False}])
    assert dev["dumps"] == 2  # the check and the screen


def test_nested_assert_keeps_its_retry(dev):
    _act([{"if": {"element": "Home", "then": [{"assert": {"screen_has": "Nope"}}]}}])
    assert dev["dumps"] == 4  # the condition, then as above


def test_fail_fast_leaves_caller_values_and_input_alone():
    nested = {"tap": {"label": "A"}}
    steps = [{"retry": {"do": [nested, {**nested, "self_heal": True}]}}]
    out = fail_fast(steps)
    assert [s["self_heal"] for s in out[0]["retry"]["do"]] == [False, True]
    assert "self_heal" not in nested and "self_heal" not in steps[0]
    assert "self_heal" not in fail_fast([{"assert": {"screen_has": "A"}}])[0]


def test_run_flow_still_self_heals(dev, tmp_path):
    flow = tmp_path / "f.yaml"
    flow.write_text("name: f\nsteps:\n  - tap: {label: Nope}\n", encoding="utf-8")
    out = json.loads(tools.handle_run_flow({"path_or_name": str(flow)})[0].text)
    assert out["ok"] is False
    assert dev["swipes"] > 0


def test_lost_device_adds_no_screen_read_with_none(dev, monkeypatch):
    from android_automation.device_errors import DeviceUnreachable

    def gone():
        raise DeviceUnreachable("device unreachable: gone")

    monkeypatch.setattr(resolver, "get_view_xml", gone)
    out = _act([{"tap_text": "A"}], return_screen="none")
    assert out["status"] == "failed" and "screen" not in out
    assert dev["described"] == []
