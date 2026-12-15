"""Tool profiles: full (default) vs lean (#7)."""

from __future__ import annotations

import asyncio
import json

import pytest

from android_automation import config, server, tools

# Raised from 18_000 for the per-tool `serial` routing property advertised
# on every tool (#29). See SCHEMA_BUDGET_BYTES in test_tool_surface.py.
# Increased further for the more detailed serial description that explains
# when it's required (clients without session ID) vs optional (with session ID).
LEAN_BUDGET_BYTES = 23_000


def _surface(profile: str):
    old = config.TOOL_PROFILE
    config.TOOL_PROFILE = profile
    try:
        return asyncio.run(server.list_tools())
    finally:
        config.TOOL_PROFILE = old


def _size(defs) -> int:
    return len(json.dumps([d.model_dump() for d in defs]).encode())


def test_full_is_the_default():
    assert config.TOOL_PROFILE in ("full", "lean")  # from env; default is full
    assert _size(_surface("full")) > _size(_surface("lean"))


def test_lean_stays_under_budget():
    defs = _surface("lean")
    assert _size(defs) <= LEAN_BUDGET_BYTES, _size(defs)
    assert len(defs) <= 30


def test_lean_keeps_the_ui_loop():
    names = {d.name for d in _surface("lean")}
    for required in ("get_screen_description", "get_ui_tree", "search_elements",
                     "tap", "tap_text", "set_text", "scroll", "swipe",
                     "screenshot", "device_power", "emulator", "app"):
        assert required in names, required


def test_lean_drops_the_specialist_surface():
    names = {d.name for d in _surface("lean")}
    for dropped in ("run_flow", "validate_flow", "new_flow",
                    "search_logcat", "adb_shell", "run_as_sqlite3", "annotate",
                    "get_recovery_screenshot"):
        assert dropped not in names, dropped


def test_full_keeps_everything():
    names = {d.name for d in _surface("full")}
    assert {"run_flow", "search_logcat", "adb_shell", "annotate"} <= names


def test_hidden_tools_still_dispatch():
    """A profile hides schemas; it must never break a call by name."""
    for name in ("run_flow", "search_logcat", "adb_shell"):
        assert name in tools.HANDLERS


def test_unknown_profile_falls_back_to_full():
    defs = _surface("gigantic")
    assert {d.name for d in defs} == {d.name for d in _surface("full")}


def test_lean_surface_is_a_subset_of_full():
    lean = {d.name for d in _surface("lean")}
    full = {d.name for d in _surface("full")}
    assert lean <= full
