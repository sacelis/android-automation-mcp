"""Diff-on-by-default and the snapshot cache (#5).

The point of the change: an interaction should report what it changed without a
follow-up tree read, and the before-snapshot should usually be free.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest
from mcp.types import TextContent

from android_automation import tools, ui_diff


def _fake_snap(tag: str = "s") -> dict:
    return {"tree": None, "nodes": [], "window_info": {}, "xml": f"<hierarchy>{tag}</hierarchy>",
            "activity": "Act", "has_dialog": False}


@pytest.fixture()
def recorder(monkeypatch):
    """Count snapshot calls and stub the renderer."""
    state = {"snapshots": 0, "rendered": 0, "invalidated": 0}

    def fake_snapshot():
        state["snapshots"] += 1
        return _fake_snap(str(state["snapshots"]))

    def fake_render(before, after):
        state["rendered"] += 1
        return "## UI diff\n+ changed"

    monkeypatch.setattr(ui_diff, "snapshot", fake_snapshot)
    monkeypatch.setattr(ui_diff, "render", fake_render)
    monkeypatch.setattr(ui_diff, "cached", lambda max_age=None: state.get("cached"))
    monkeypatch.setattr(ui_diff, "invalidate", lambda: state.__setitem__("invalidated", state["invalidated"] + 1))
    return state


def test_diff_is_on_by_default(recorder):
    out = tools._maybe_ui_diff({}, lambda: [TextContent(type="text", text="Tapped (1, 2)")])
    assert "Tapped (1, 2)" in out[0].text
    assert "## UI diff" in out[0].text
    assert recorder["snapshots"] == 2  # cold cache: before + after


def test_diff_false_disables_and_still_invalidates(recorder):
    out = tools._maybe_ui_diff({"diff": False}, lambda: [TextContent(type="text", text="Tapped")])
    assert out[0].text == "Tapped"
    assert recorder["snapshots"] == 0
    assert recorder["invalidated"] == 1


def test_warm_cache_needs_only_the_after_snapshot(recorder):
    recorder["cached"] = _fake_snap("cached")
    out = tools._maybe_ui_diff({}, lambda: [TextContent(type="text", text="Tapped")])
    assert recorder["snapshots"] == 1
    assert "## UI diff" in out[0].text


def test_diff_fresh_bypasses_the_cache(recorder):
    recorder["cached"] = _fake_snap("cached")
    tools._maybe_ui_diff({"diff_fresh": True}, lambda: [TextContent(type="text", text="Tapped")])
    assert recorder["snapshots"] == 2


def test_cache_is_invalidated_after_acting(recorder):
    recorder["cached"] = _fake_snap("cached")
    tools._maybe_ui_diff({}, lambda: [TextContent(type="text", text="Tapped")])
    assert recorder["invalidated"] == 1


# ── the cache itself ─────────────────────────────────────────────────────


def test_cache_returns_within_ttl_and_expires():
    ui_diff.invalidate()
    assert ui_diff.cached() is None
    ui_diff.remember(_fake_snap("a"))
    assert ui_diff.cached() is not None
    assert ui_diff.cached(max_age=0) is None  # 0 = always stale


def test_cache_invalidate_clears():
    ui_diff.remember(_fake_snap("b"))
    ui_diff.invalidate()
    assert ui_diff.cached() is None


# ── tap_and_verify: one dump per snapshot ────────────────────────────────


def test_tap_and_verify_takes_one_dump_per_snapshot(monkeypatch):
    dumps = {"n": 0}
    xml = ('<hierarchy><node class="android.widget.TextView" text="A" '
           'bounds="[0,0][10,10]" enabled="true" /></hierarchy>')

    def fake_xml():
        dumps["n"] += 1
        return xml

    monkeypatch.setattr(tools.vt, "get_view_xml", fake_xml)
    # get_view_xml_collapsed would be a second dump — it must not be used.
    monkeypatch.setattr(tools.vt, "get_view_xml_collapsed",
                        lambda: pytest.fail("tap_and_verify must not re-dump"))
    monkeypatch.setattr(tools.win, "get_window_info", lambda: {"windows": [], "hasDialog": False})
    monkeypatch.setattr(tools.dev, "cached_activity", lambda: "Act")
    monkeypatch.setattr(tools.dev, "get_device", lambda: type(
        "D", (), {"shell": staticmethod(lambda *a, **k: "")})())
    monkeypatch.setattr(tools.uid, "remember", lambda snap: None)

    tools.handle_tap_and_verify({"x": 1, "y": 2, "wait_ms": 0})
    assert dumps["n"] == 2  # before + after, one dump each


def test_tap_and_verify_payload_stays_small(monkeypatch):
    xml = ('<hierarchy><node class="android.widget.TextView" text="A" '
           'bounds="[0,0][10,10]" enabled="true" /></hierarchy>')
    monkeypatch.setattr(tools.vt, "get_view_xml", lambda: xml)
    monkeypatch.setattr(tools.win, "get_window_info", lambda: {"windows": [], "hasDialog": False})
    monkeypatch.setattr(tools.dev, "cached_activity", lambda: "Act")
    monkeypatch.setattr(tools.dev, "get_device", lambda: type(
        "D", (), {"shell": staticmethod(lambda *a, **k: "")})())
    monkeypatch.setattr(tools.uid, "remember", lambda snap: None)

    out = tools.handle_tap_and_verify({"x": 1, "y": 2, "wait_ms": 0, "expect": {"dialog": False}})[0].text
    assert len(out.encode()) < 2000
    assert "view_tree" not in out  # return_tree defaults off
