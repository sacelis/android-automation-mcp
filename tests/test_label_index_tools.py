"""The optional `index` on label-targeting actions (tools, server schema, recovery).

Everything here is mocked: the UI tree is a fixed XML string, and the device
records shell commands instead of sending them. No real device is touched.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from android_automation import analysis, device, recovery, resolver, server, tools
from android_automation import view_tree
from android_automation.flows.actions import StepFailed

# Three "Save" buttons stacked top to bottom, and one "Cancel".
#   Save #1 centre (100,110), Save #2 centre (100,510), Save #3 centre (100,910)
XML = """<?xml version='1.0' encoding='UTF-8'?>
<hierarchy rotation="0">
  <node class="android.widget.FrameLayout" package="com.example.app" text="" clickable="false" bounds="[0,0][1080,2000]">
    <node class="android.widget.Button" package="com.example.app" text="Save" clickable="true" bounds="[0,80][200,140]" />
    <node class="android.widget.Button" package="com.example.app" text="Save" clickable="true" bounds="[0,480][200,540]" />
    <node class="android.widget.Button" package="com.example.app" text="Save" clickable="true" bounds="[0,880][200,940]" />
    <node class="android.widget.Button" package="com.example.app" text="Cancel" clickable="true" bounds="[400,1200][600,1260]" />
  </node>
</hierarchy>
"""


class FakeDevice:
    def __init__(self):
        self.commands: list[str] = []

    def shell(self, cmd, timeout=None):
        self.commands.append(cmd)
        return ""


@pytest.fixture
def fake_device(monkeypatch):
    fake = FakeDevice()
    monkeypatch.setattr(device, "get_device", lambda *a, **k: fake)
    monkeypatch.setattr(resolver, "get_view_xml", lambda *a, **k: XML)
    # No real screen reads from the recovery context or scroll helpers.
    monkeypatch.setattr(tools, "handle_get_screen_description", lambda args: [])
    monkeypatch.setattr(device, "quick_activity", lambda *a, **k: "com.example.app/.Main")
    monkeypatch.setattr(view_tree, "get_view_xml", lambda *a, **k: XML)
    return fake


def _reply(result) -> dict:
    return json.loads(result[0].text)


def test_tap_text_index_selects_expected_match(fake_device):
    out = _reply(tools.handle_tap_text({"label": "Save", "index": 2, "diff": False}))
    assert out["status"] == "tapped"
    assert (out["x"], out["y"]) == (100, 510)
    assert fake_device.commands == ["input tap 100 510"]


def test_tap_text_last_selects_bottom_match(fake_device):
    out = _reply(tools.handle_tap_text({"label": "Save", "index": "last", "diff": False}))
    assert (out["x"], out["y"]) == (100, 910)
    assert fake_device.commands == ["input tap 100 910"]


def test_tap_text_index_out_of_range_reports_match_count(fake_device):
    out = _reply(tools.handle_tap_text({"label": "Cancel", "index": 3, "diff": False}))
    assert out["status"] == "not_found"
    assert out["matches"] == 1
    assert "1 match" in out["reason"]
    assert fake_device.commands == []


@pytest.mark.parametrize("bad", [0, "abc", True, 1.5])
def test_invalid_index_is_rejected_without_tapping(fake_device, bad):
    out = _reply(tools.handle_tap_text({"label": "Save", "index": bad, "diff": False}))
    assert out["status"] == "error"
    assert "index" in out["message"]
    assert fake_device.commands == []


def test_tap_any_skips_label_with_too_few_matches(fake_device):
    # "Cancel" has one match, so index 2 skips it; "Save" has three and is tapped.
    out = _reply(tools.handle_tap_any({"labels": ["Cancel", "Save"], "index": 2, "diff": False}))
    assert out["status"] == "tapped"
    assert out["label"] == "Save"
    assert fake_device.commands == ["input tap 100 510"]


def test_default_without_index_is_ambiguous_with_hint(fake_device):
    out = _reply(tools.handle_tap_text({"label": "Save", "diff": False}))
    assert out["status"] == "ambiguous"
    assert len(out["matches"]) == 3
    assert "index" in out["hint"]
    assert fake_device.commands == []


def test_scroll_to_text_stops_when_index_out_of_range(fake_device, monkeypatch):
    scrolls: list = []
    monkeypatch.setattr(analysis, "perform_scroll", lambda **kw: scrolls.append(kw) or {})
    out = _reply(tools.handle_scroll_to_text({"label": "Cancel", "index": 2, "diff": False}))
    assert out["status"] == "not_found"
    assert out["matches"] == 1
    assert scrolls == []


def test_scroll_to_text_index_in_range_taps(fake_device):
    out = _reply(tools.handle_scroll_to_text({"label": "Save", "index": 3, "tap": True}))
    assert out["status"] == "found"
    assert out["tapped"] is True
    assert fake_device.commands == ["input tap 100 910"]


def test_apply_recovery_tap_with_index_chooses_right_element(fake_device):
    action = recovery.RecoveryAction(action="tap", params={"label": "Save", "index": 2})
    result = recovery.apply_recovery_action(action)
    assert result["ok"] is True
    assert (result["x"], result["y"]) == (100, 510)
    assert fake_device.commands == ["input tap 100 510"]


def test_apply_recovery_tap_bad_index_is_an_error(fake_device):
    action = recovery.RecoveryAction(action="tap", params={"label": "Save", "index": 0})
    result = recovery.apply_recovery_action(action)
    assert result["ok"] is False
    assert fake_device.commands == []


def test_fallback_scroll_to_out_of_range_fails_without_scrolling(fake_device, monkeypatch):
    scrolls: list = []
    monkeypatch.setattr(analysis, "perform_scroll", lambda **kw: scrolls.append(kw) or {})
    with pytest.raises(StepFailed, match="1 match"):
        recovery._fallback_scroll_to("Cancel", recovery.RecoveryContext(), index=2)
    assert scrolls == []


def test_derive_fallbacks_keeps_index():
    tap = recovery.derive_fallbacks("tap", {"label": "Save", "index": 2})
    assert tap == [{"type": "scroll_to", "label": "Save", "index": 2}]

    set_text = recovery.derive_fallbacks("set_text", {"label": "Save", "index": "last"})
    assert set_text == [{"type": "scroll_to", "label": "Save", "index": "last"}]

    tap_any = recovery.derive_fallbacks("tap_any", {"labels": ["Save", "Cancel"], "index": 1})
    assert tap_any == [{"type": "scroll_to", "label": "Save", "index": 1},
                       {"type": "scroll_to", "label": "Cancel", "index": 1}]


def test_derive_fallbacks_omits_index_key_when_absent():
    assert recovery.derive_fallbacks("tap", {"label": "Save"}) == [
        {"type": "scroll_to", "label": "Save"}]


def test_recovery_context_hint_on_ambiguous_failure(fake_device):
    ctx = recovery.build_recovery_context(
        error="tap: 'Save' ambiguous (3 matches) — use a more specific label",
        failed_action="tap", failed_label="Save")
    data = ctx.to_dict()
    assert "index" in data["hint"]
    assert "1 at (100,110)" in data["hint"]


def test_recovery_context_has_no_hint_for_other_failures(fake_device):
    ctx = recovery.build_recovery_context(
        error="tap: 'Save' not found", failed_action="tap", failed_label="Save")
    assert "hint" not in ctx.to_dict()


def test_server_tap_text_schema_lists_index():
    defs = asyncio.run(server.list_tools())
    by_name = {d.name: d for d in defs}
    props = by_name["tap_text"].inputSchema["properties"]
    assert "index" in props
    assert props["index"]["description"]


def test_server_act_description_stays_short():
    defs = asyncio.run(server.list_tools())
    act = next(d for d in defs if d.name == "act")
    assert len(act.description) < 260


def test_server_presence_tools_have_no_index():
    defs = asyncio.run(server.list_tools())
    by_name = {d.name: d for d in defs}
    for name in ("wait_for_element", "search_elements"):
        assert "index" not in by_name[name].inputSchema.get("properties", {})
