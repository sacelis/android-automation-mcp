"""Schema-surface tests for the schema diet (#2).

The tool schema is re-sent on every request, so its size is a budget, not a
detail. These tests pin the budget and the dispatch behind the consolidated
tools, so a future tool can't quietly undo the diet.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from mcp.types import TextContent

from android_automation import server, tools

# The optional `serial` routing property is advertised on every tool (#29 —
# concurrent sessions sharing one MCP process name their target device per
# call). That costs ~5.6 KB across the surface; the budget was raised from
# 30_000 to absorb it deliberately. Anything else growing the surface past
# this needs the same kind of justification.
# Further increased for the more detailed serial description explaining when
# it's required (clients without session ID) vs optional (with session ID).
# Further increased for the get_capabilities tool (client auto-discovery).
SCHEMA_BUDGET_BYTES = 42_000


def _defs():
    return asyncio.run(server.list_tools())


@pytest.fixture(scope="module")
def defs():
    return _defs()


@pytest.fixture(scope="module")
def names(defs):
    return {d.name for d in defs}


# ── the budget itself ────────────────────────────────────────────────────


def test_schema_stays_under_budget(defs):
    blob = json.dumps([d.model_dump() for d in defs])
    size = len(blob.encode())
    assert size <= SCHEMA_BUDGET_BYTES, f"schema is {size} B (budget {SCHEMA_BUDGET_BYTES} B)"


def test_every_schema_is_documented(defs):
    """A tool with no description is a tool the model will misuse."""
    empty = [d.name for d in defs if not (d.description or "").strip()]
    assert empty == []


def test_descriptions_stay_short(defs):
    long = [(d.name, len(d.description)) for d in defs if len(d.description) > 260]
    assert long == [], f"descriptions over 260 chars: {long}"


# ── consolidated surface ─────────────────────────────────────────────────


CONSOLIDATED = {"device_power", "emulator", "annotate", "app"}
CONSOLIDATED_AWAY = {
    "wake_device", "sleep_device", "shutdown_device", "device_status",
    "keep_screen_on", "restore_screen_timeout", "lower_brightness",
    "restore_brightness", "setup_emulator", "start_emulator", "stop_emulator",
    "dismiss_system_dialogs", "disable_animations", "annotate_box",
    "annotate_arrow", "get_annotations", "launch_package", "force_stop_app",
    "clear_app_data", "view_tree_xml", "find_element", "set_text_in",
}


def test_consolidated_tools_are_exposed(names):
    assert CONSOLIDATED <= names


def test_consolidated_away_tools_are_gone(names):
    assert names & CONSOLIDATED_AWAY == set()


def test_old_names_still_dispatch(names):
    """Shrinking the schema must not break callers that know the old names."""
    for old in ("wake_device", "annotate_box", "view_tree_xml"):
        assert old in tools.HANDLERS, old
        assert old not in names


def test_get_ui_tree_offers_xml_format(defs):
    props = {d.name: d for d in defs}["get_ui_tree"].inputSchema["properties"]
    assert props["format"]["enum"] == ["markdown", "xml", "summary", "objects"]


# ── dispatch ─────────────────────────────────────────────────────────────


def _ok(label: str):
    return lambda args: [TextContent(type="text", text=label)]


def test_device_power_routes_each_action(monkeypatch):
    monkeypatch.setattr(tools, "handle_device_status", _ok("status"))
    monkeypatch.setattr(tools, "handle_wake_device", _ok("wake"))
    assert tools.handle_device_power({"action": "status"})[0].text == "status"
    assert tools.handle_device_power({"action": "wake"})[0].text == "wake"


def test_device_power_unknown_action_lists_choices():
    out = json.loads(tools.handle_device_power({"action": "explode"})[0].text)
    assert out["status"] == "error"
    assert "wake" in out["actions"] and "status" in out["actions"]


def test_emulator_defaults_to_setup(monkeypatch):
    monkeypatch.setattr(tools, "handle_setup_emulator", _ok("setup"))
    assert tools.handle_emulator({})[0].text == "setup"


def test_emulator_routes_hygiene(monkeypatch):
    monkeypatch.setattr(tools, "handle_disable_animations", _ok("anim"))
    monkeypatch.setattr(tools, "handle_dismiss_system_dialogs", _ok("dialogs"))
    assert tools.handle_emulator({"action": "disable_animations"})[0].text == "anim"
    assert tools.handle_emulator({"action": "dismiss_dialogs"})[0].text == "dialogs"


def test_annotate_infers_kind_from_arguments(monkeypatch):
    monkeypatch.setattr(tools, "handle_annotate_toast", _ok("toast"))
    monkeypatch.setattr(tools, "handle_annotate_box", _ok("box"))
    monkeypatch.setattr(tools, "handle_annotate_arrow", _ok("arrow"))
    monkeypatch.setattr(tools, "handle_get_annotations", _ok("list"))
    assert tools.handle_annotate({"message": "hi", "x": 1, "y": 2})[0].text == "toast"
    assert tools.handle_annotate({"x1": 1, "y1": 2, "x2": 3, "y2": 4})[0].text == "box"
    assert tools.handle_annotate({"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4})[0].text == "arrow"
    assert tools.handle_annotate({"kind": "list"})[0].text == "list"


def test_app_routes_package_lifecycle(monkeypatch):
    monkeypatch.setattr(tools, "handle_launch_package", _ok("launch"))
    monkeypatch.setattr(tools, "handle_force_stop_app", _ok("stop"))
    monkeypatch.setattr(tools, "handle_clear_app_data", _ok("clear"))
    for action, expected in (("launch", "launch"), ("stop", "stop"), ("clear_data", "clear")):
        assert tools.handle_app({"action": action, "package_name": "p"})[0].text == expected
