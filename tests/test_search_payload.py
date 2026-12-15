"""Tests for compact search results and the per-tool payload caps (#3).

The fixture mimics a real uiautomator dump: `enabled` is always present (the
framework emits it), which is what lets compact_match distinguish an explicitly
disabled node from a hand-written one.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from android_automation import elements as el
from android_automation import server, tools, device as dev


def _node(**attrs: str) -> str:
    base = {
        "index": "0",
        "class": "android.widget.TextView",
        "text": "",
        "resource-id": "",
        "content-desc": "",
        "clickable": "false",
        "enabled": "true",
        "bounds": "[0,0][10,10]",
    }
    base.update(attrs)
    return "<node " + " ".join(f'{k}="{v}"' for k, v in base.items()) + " />"


def _screen(n: int = 15) -> str:
    rows = "\n".join(
        _node(**{"text": f"Coca cola {i}",
                 "resource-id": f"com.example.app:id/item_{i}",
                 "bounds": f"[240,{700 + i * 60}][840,{740 + i * 60}]",
                 "clickable": "true"})
        for i in range(n)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><hierarchy rotation="0">'
        f'<node index="0" class="android.widget.FrameLayout" text="" bounds="[0,0][1080,2104]">{rows}</node>'
        "</hierarchy>"
    )


# ── compact rendering ────────────────────────────────────────────────────


def test_compact_match_is_one_line_with_what_matters():
    import xml.etree.ElementTree as ET
    info = el.element_to_info(ET.fromstring(_node(
        **{"class": "android.widget.Button", "text": "Pay it now",
           "resource-id": "com.example.app:id/pay_now",
           "bounds": "[700,1900][1000,2050]", "clickable": "true"})))
    line = el.compact_match(info)
    assert "\n" not in line
    assert line.startswith("Button #pay_now \"Pay it now\" [700,1900][1000,2050] clickable")


def test_compact_match_uses_desc_and_marks_disabled():
    import xml.etree.ElementTree as ET
    info = el.element_to_info(ET.fromstring(_node(
        **{"class": "android.widget.ImageButton", "content-desc": "Back", "enabled": "false"})))
    line = el.compact_match(info)
    assert '(desc="Back")' in line
    assert "disabled" in line


# ── default limit ────────────────────────────────────────────────────────


def test_default_limit_caps_matches_and_says_so():
    payload = json.loads(tools.search_elements_result(_screen(15), {"text": "Coca cola"}))
    assert payload["found"] is True
    assert payload["count"] == 15
    assert payload["returned"] == 10
    assert payload["truncated"] is True
    assert "raise limit" in payload["hint"]
    assert len(payload["matches"]) == 10
    assert isinstance(payload["matches"][0], str)


def test_limit_zero_returns_all():
    payload = json.loads(tools.search_elements_result(
        _screen(15), {"text": "Coca cola", "limit": 0}))
    assert payload["returned"] == 15
    assert "truncated" not in payload


def test_detail_true_returns_full_records():
    payload = json.loads(tools.search_elements_result(
        _screen(3), {"text": "Coca cola", "detail": True}))
    assert isinstance(payload["matches"][0], dict)
    assert payload["matches"][0]["bounds"].startswith("[240,")


def test_no_match_shape():
    payload = json.loads(tools.search_elements_result(_screen(3), {"text": "nope"}))
    assert payload == {"found": False, "count": 0, "matches": []}


def test_unfiltered_46_match_search_stays_under_2kb():
    """The payload this ticket exists for: 24,530 B before, ~1 KB now."""
    xml = _screen(46)
    out = tools.search_elements_result(xml, {"text": "Coca cola"})
    assert len(out.encode()) <= 2048, len(out.encode())
    payload = json.loads(out)
    assert payload["count"] == 46 and payload["returned"] == 10


def test_byte_ceiling_with_detail_stays_bounded():
    out = tools.search_elements_result(_screen(46), {"detail": True, "limit": 10})
    assert len(out.encode()) < 6000


# ── schema defaults that the caps rely on ────────────────────────────────


@pytest.fixture(scope="module")
def schemas():
    defs = asyncio.run(server.list_tools())
    return {d.name: (d.model_dump() if hasattr(d, "model_dump") else d.dict()) for d in defs}


def test_search_elements_exposes_limit_and_detail(schemas):
    props = schemas["search_elements"]["inputSchema"]["properties"]
    assert "limit" in props and "detail" in props
    assert "10" in props["limit"]["description"]


def test_logcat_default_is_50_lines(schemas):
    props = schemas["search_logcat"]["inputSchema"]["properties"]
    assert "default: 50" in props["lines"]["description"]


def test_xml_dump_is_reachable_through_get_ui_tree(schemas, monkeypatch):
    """view_tree_xml folded into get_ui_tree(format="xml") — the cap still applies."""
    fmt = schemas["get_ui_tree"]["inputSchema"]["properties"]["format"]
    assert "xml" in fmt["enum"]
    # Mock the view tree to avoid real ADB calls
    monkeypatch.setattr(tools.vt, "get_view_xml", lambda: "<hierarchy>" + "<node />" * 5000 + "</hierarchy>")
    token = dev.set_route_serial("emulator-5554")
    try:
        out = tools.handle_view_tree_xml({"max_bytes": 2000})[0].text
    finally:
        dev.reset_route_serial(token)
    assert len(out.encode()) <= 2000
    assert "truncated" in out


def test_screenshot_exposes_scale(schemas):
    assert "scale" in schemas["screenshot"]["inputSchema"]["properties"]


def test_recovery_screenshot_ui_tree_is_opt_in(schemas):
    props = schemas["get_recovery_screenshot"]["inputSchema"]["properties"]
    assert "default: false" in props["include_ui_tree"]["description"]


# ── handler-level caps ───────────────────────────────────────────────────


def test_view_tree_xml_reports_truncation(monkeypatch):
    big = "<hierarchy>" + "<node />" * 5000 + "</hierarchy>"
    monkeypatch.setattr(tools.vt, "get_view_xml", lambda: big)
    token = dev.set_route_serial("emulator-5554")
    try:
        out = tools.handle_view_tree_xml({"max_bytes": 4000})[0].text
    finally:
        dev.reset_route_serial(token)
    assert len(out.encode()) <= 4000
    assert "truncated" in out


def test_view_tree_xml_without_cap(monkeypatch):
    small = "<hierarchy><node /></hierarchy>"
    monkeypatch.setattr(tools.vt, "get_view_xml", lambda: small)
    token = dev.set_route_serial("emulator-5554")
    try:
        assert tools.handle_view_tree_xml({"max_bytes": 0})[0].text == small
    finally:
        dev.reset_route_serial(token)


def test_logcat_default_50(monkeypatch):
    lines = [f"01-01 00:00:00.000 I/Tag({i}): line {i}" for i in range(500)]
    captured = {}

    class FakeDev:
        serial = "fake"

        def shell(self, cmd, timeout=None, encoding=None):
            captured["cmd"] = cmd
            return "\n".join(lines)

    monkeypatch.setattr(tools.dev, "get_device", lambda: FakeDev())
    out = json.loads(tools.handle_search_logcat({})[0].text)
    assert out["meta"]["returned_lines"] == 50
    assert out["meta"]["total_lines"] == 500
    assert out["meta"]["truncated"] is True
