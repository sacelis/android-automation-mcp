"""Issue #12: a failed step must leave the screen as it found it.

A `tap` whose label is missing runs a derived scroll_to fallback (up to 8
swipes). When the label never appears, the list used to stay scrolled to the
bottom, so a corrected step on resume ran on the wrong screen and its own
one-way fallback could not find the target. The list is faked: each swipe moves
a viewport over a fixed list and the resolver reads that viewport.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from android_automation import analysis, recovery, resolver, tools
from android_automation.flows import engine
from android_automation.flows.actions import StepFailed

ITEMS = ["Network", "Display", "Sound", "Storage", "Battery", "Apps", "Users",
         "Accounts", "Privacy", "Location", "Security", "About"]
WINDOW = 3


def _xml(labels):
    nodes = "".join(
        f"<node text='{t}' content-desc='' class='android.widget.TextView' "
        f"clickable='false' bounds='[0,0][100,50]' resource-id=''/>" for t in labels)
    return f"<?xml version='1.0'?><hierarchy>{nodes}</hierarchy>"


@pytest.fixture
def lst(monkeypatch, tmp_path):
    st = SimpleNamespace(offset=0, swipes=[], taps=[])

    def visible():
        return ITEMS[st.offset:st.offset + WINDOW]

    def fake_scroll(direction, pre_xml=None, viewport=None, post_xml_out=None, **kw):
        st.swipes.append(direction)
        step = 1 if direction == "down" else -1
        st.offset = max(0, min(len(ITEMS) - WINDOW, st.offset + step))
        if post_xml_out is not None:
            post_xml_out.append(_xml(visible()))
        return {"scrolled": True, "direction": direction}

    def fake_tap(label, settle=True):
        r = resolver.resolve(label, strict=True)
        if not r.found:
            raise StepFailed(f"tap: '{label}' not found")
        st.taps.append(label)
        return {"label": label, "x": 1, "y": 2}

    monkeypatch.setattr(analysis, "perform_scroll", fake_scroll)
    monkeypatch.setattr(resolver, "get_view_xml", lambda: _xml(visible()))
    monkeypatch.setattr(engine, "_tap_label", fake_tap)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    monkeypatch.setattr(recovery, "build_recovery_context",
                        lambda error, failed_action="", failed_label="", fallbacks_tried=None:
                        recovery.RecoveryContext(failed_action=failed_action,
                                                 failed_label=failed_label, error=error))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    with recovery._runs_lock:
        recovery._runs.clear()
    yield st
    with recovery._runs_lock:
        recovery._runs.clear()


def _ctx():
    return recovery.RecoveryContext(failed_action="tap", failed_label="x", error="e")


def test_failed_fallback_scroll_restores_the_list_position(lst):
    lst.offset = 2
    with pytest.raises(StepFailed):
        recovery._fallback_scroll_to("Nope", _ctx())
    assert lst.offset == 2  # as found
    assert lst.swipes.count("down") == 8


def test_restore_only_undoes_swipes_that_moved(lst):
    # 9 swipes of travel are left at offset 0 -> the list ends after 9; start near
    # the end so most of the 8 down swipes do nothing, and restore must not overshoot.
    lst.offset = len(ITEMS) - WINDOW - 2
    start = lst.offset
    with pytest.raises(StepFailed):
        recovery._fallback_scroll_to("Nope", _ctx())
    assert lst.offset == start
    assert lst.swipes.count("up") == 2


def test_successful_fallback_is_unchanged(lst):
    recovery._fallback_scroll_to("Storage", _ctx())
    assert lst.offset == 1 and lst.swipes == ["down"]  # stops where found, no restore


def test_already_visible_does_no_swipe(lst):
    recovery._fallback_scroll_to("Network", _ctx())
    assert lst.swipes == []


def test_corrected_step_succeeds_on_resume_after_failed_tap(lst, tmp_path):
    flow = tmp_path / "f.yaml"
    flow.write_text("name: f\nsteps:\n  - tap: {label: \"Stor4ge Nope\"}\n", encoding="utf-8")
    lst.offset = 1  # Storage is visible here but not at the bottom of the list
    first = json.loads(tools.handle_run_flow_with_recovery(
        {"path_or_name": str(flow)})[0].text)
    assert first["status"] == "needs_recovery"
    assert lst.offset == 1

    second = json.loads(tools.handle_run_flow_with_recovery(
        {"path_or_name": str(flow), "recovery_context": first["recovery_context"],
         "test_patch": [{"op": "replace_step", "step_index": 0,
                         "step": {"tap": {"label": "Storage"}}}]})[0].text)
    assert second["ok"] is True, second
    assert lst.taps == ["Storage"]
