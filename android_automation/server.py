"""
MCP server for Android emulator interaction via ADB.

Provides tools for:
- Screenshot capture and visual analysis
- UI interaction (tap, swipe, input, keys)
- View tree inspection and element finding
- Screenshot annotation overlays (toasts, boxes, arrows)
- Screenshot comparison against saved references
- APK installation and activity launching
"""

from __future__ import annotations

import atexit
import json
import os
import sys
import time
from contextlib import nullcontext
from io import TextIOWrapper

import anyio
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp import types
from mcp.types import Tool

from . import config
from . import device as dev
from . import errors
from .device_errors import DeviceUnreachable, is_device_unreachable
from . import payload
from . import session_scope
from . import tools
from .models import to_json
from .tools import HANDLERS

# ── Server instance ──────────────────────────────────────────────────────

server = Server("android-automation")

# ── Session lifecycle ───────────────────────────────────────────────────────

_session_initialized = False


def _cleanup_session_sync():
    """Synchronous wrapper for atexit cleanup. Restores device state on shutdown."""
    try:
        from . import device as _dev
        _dev.restore_all_device_state()
    except Exception:
        pass


atexit.register(_cleanup_session_sync)


async def _ensure_session():
    """Initialize device state on first tool call."""
    global _session_initialized
    if _session_initialized:
        return
    try:
        from . import device as _dev
        _dev.get_device()
        _session_initialized = True
        serial = _dev.active_serial()
        _log("INFO", f"Session initialized: device_type={_dev.device_type(serial)}, serial={serial}")
    except Exception as exc:
        _log("WARNING", f"Session not initialized (device offline): {exc}")

# ── Logging ──────────────────────────────────────────────────────────────
# Single implementation lives in device.log (stderr + append to the log
# file), so tool/device events survive in SCREENSHOT_DIR for triage.


def _log(level: str, message: str):
    dev.log(level, message)


_log("INFO", f"MCP server starting \u2014 PID {os.getpid()}")
_log("INFO", f"ADB: {config.ADB_HOST}:{config.ADB_PORT}, screenshots: {config.SCREENSHOT_DIR}")

# Ensure directories exist
config.SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
(config.SCREENSHOT_DIR / "references").mkdir(parents=True, exist_ok=True)

# ── Tool surface (schema diet, #2) ───────────────────────────────────────
# 68 separate tools cost ~44 KB of JSON in *every* request, and ~65% of that was
# surface a UI loop never touches. Families that were one-tool-per-verb are now
# one tool with an `action`/`kind` discriminator. The old handlers stay
# registered in HANDLERS, so old call names still dispatch — only the schema
# shrinks, and saved flows/tests keep working.

def _schema(required: list[str] | None = None, **props) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


# The optional routing argument every tool accepts: a client that does not send
# a session ID in _meta (e.g., Claude Desktop, Cursor, generic MCP clients)
# MUST pass serial= on every tool call, or set ANDROID_SERIAL /
# ANDROID_AUTOMATION_PIN_DEVICE environment variables. Clients with session IDs
# (OpenCode, future clients using mcp/sessionId) can call select_device() once
# and then omit serial on subsequent calls. Injected on every advertised tool.
_SERIAL_PROP = {
    "type": "string",
    "description": "Device serial. Optional when the session holds a device; required otherwise.",
}


def _inject_serial(surface: list) -> list:
    """Advertise the `serial` routing property on every tool.

    A tool that already defines `serial` (select_device) keeps its own.
    """
    out = []
    for d in surface:
        schema = getattr(d, "inputSchema", None)
        props = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(props, dict) or "serial" in props:
            out.append(d)
            continue
        new_schema = dict(schema)
        new_props = dict(props)
        new_props["serial"] = _SERIAL_PROP
        new_schema["properties"] = new_props
        out.append(d.model_copy(update={"inputSchema": new_schema}))
    return out


_CONSOLIDATED = [
    Tool(
        name="device_power",
        description="Device power/state: wake, sleep, shutdown, status, keep_awake, "
        "restore_timeout, dim (minimum brightness), restore_brightness.",
        inputSchema=_schema(
            ["action"],
            action={"type": "string", "enum": [
                "wake", "sleep", "shutdown", "status", "keep_awake",
                "restore_timeout", "dim", "restore_brightness"]},
            timeout_seconds={"type": "integer", "description": "keep_awake: seconds (default 300, 0 = never)"},
        ),
    ),
    Tool(
        name="emulator",
        description="System lifecycle: setup (boot check + optional APK install), start/stop/list "
        "(SDK emulator; avd=, serial=), dismiss_dialogs (ANR overlays), disable_animations.",
        inputSchema=_schema(
            [],
            action={"type": "string", "enum": [
                "setup", "start", "stop", "list", "dismiss_dialogs", "disable_animations"],
                "description": "Default: setup"},
            apk_path={"type": "string", "description": "setup: APK to install after boot"},
            wipe_data={"type": "boolean", "description": "setup: clear app data before launch"},
            avd={"type": "string", "description": "start: AVD name (see list). Default EMULATOR_AVD, or the only AVD."},
            serial={"type": "string", "description": "stop: emulator serial, e.g. emulator-5554. Default: the active device."},
            session_name={"type": "string", "description": "start: instance name for the EMULATOR_API_URL service only"},
        ),
    ),
    Tool(
        name="annotate",
        description="Burn markers into later screenshots; kind selects toast, box, arrow or list.",
        inputSchema=_schema(
            ["kind"],
            kind={"type": "string", "enum": ["toast", "box", "arrow", "list"]},
            message={"type": "string", "description": "toast text"},
            x={"type": "integer", "description": "toast x"},
            y={"type": "integer", "description": "toast y"},
            level={"type": "string", "enum": ["info", "warn", "error"]},
            x1={"type": "integer", "description": "box left"},
            y1={"type": "integer", "description": "box top"},
            x2={"type": "integer", "description": "box right"},
            y2={"type": "integer", "description": "box bottom"},
            label={"type": "string", "description": "box/arrow label"},
            color={"type": "string", "description": "color name or hex"},
            from_x={"type": "integer"}, from_y={"type": "integer"},
            to_x={"type": "integer"}, to_y={"type": "integer"},
        ),
    ),
    Tool(
        name="app",
        description="Package lifecycle: launch, stop (force-stop), clear_data (wipe "
        "databases/prefs/cache). Installing is install_apk.",
        inputSchema=_schema(
            ["action", "package_name"],
            action={"type": "string", "enum": ["launch", "stop", "clear_data"]},
            package_name={"type": "string", "description": "e.g. com.example.app"},
        ),
    ),
    Tool(
        name="act",
        description="Run steps in ONE call; a line each. Steps: tap (label/x,y)/long_press/swipe (finger dir)/scroll/scroll_to_end/pinch (out=zoom in)/set_text/scroll_to/press_key/open_link/assert/assert_log/wait/wait_until + shorthands {tap_text:X}, {wait:0.6}, {assert:Total}.",
        inputSchema=_schema(
            ["steps"],
            steps={"type": "array", "items": {"type": "object"}, "description": 'e.g. [{tap_text:"X"},{wait:0.6}]'},
            stop_on_failure={"type": "boolean", "description": "Stop at first failure (default true)"},
            return_screen={"type": "string", "enum": ["summary", "none", "tree"]},
            step_timeout_s={"type": "number", "description": "Clamp for wait/wait_until (default 10)"},
        ),
    ),
]

# Old tool name -> the consolidated tool that now covers it.
_REPLACED_BY = {
    "wake_device": "device_power",
    "sleep_device": "device_power",
    "shutdown_device": "device_power",
    "device_status": "device_power",
    "keep_screen_on": "device_power",
    "restore_screen_timeout": "device_power",
    "lower_brightness": "device_power",
    "restore_brightness": "device_power",
    "setup_emulator": "emulator",
    "start_emulator": "emulator",
    "stop_emulator": "emulator",
    "dismiss_system_dialogs": "emulator",
    "disable_animations": "emulator",
    "annotate": "annotate",
    "annotate_box": "annotate",
    "annotate_arrow": "annotate",
    "get_annotations": "annotate",
    "launch_package": "app",
    "force_stop_app": "app",
    "clear_app_data": "app",
    "view_tree_xml": "get_ui_tree",
    "find_element": "search_elements",
    "set_text_in": "set_text",
}


# The lean surface: inspect + interact + the handful of session tools a UI loop
# needs. Deliberately excludes flows, logcat, annotations and the
# emulator/power extras — reachable by name, just not advertised.
_LEAN_TOOLS = frozenset({
    # inspect
    "get_screen_description", "get_ui_tree", "get_window_info", "screenshot",
    "search_elements", "wait_for_element", "get_current_activity",
    # interact
    "act", "tap", "tap_text", "tap_any", "tap_and_verify", "set_text", "press_key",
    "input_pin", "swipe", "scroll", "scroll_to_text", "scroll_to_end",
    "long_press",
    # session essentials
    "device_power", "emulator", "app", "install_apk",
    "list_devices", "select_device", "unlock_emulator",
})


def _apply_surface(defs: list, profile: str | None = None) -> list:
    """Drop consolidated-away tools, then append the consolidated ones.

    With ANDROID_AUTOMATION_TOOL_PROFILE=lean the result is additionally
    filtered to `_LEAN_TOOLS`. Finally every advertised tool gains the
    `serial` routing property (required for clients without session ID).
    """
    kept = [d for d in defs if getattr(d, "name", "") not in _REPLACED_BY]
    surface = kept + _CONSOLIDATED
    if profile is None:
        profile = getattr(config, "TOOL_PROFILE", "full")
    if profile == "lean":
        surface = [d for d in surface if getattr(d, "name", "") in _LEAN_TOOLS]
    return _inject_serial(surface)


# ── Tool definitions ─────────────────────────────────────────────────────


def _build_tool_defs() -> list:
    """Every tool definition, before the profile filter is applied."""
    _tools = [
        # ---- Server info / Capabilities ----
        Tool(
            name="get_capabilities",
            description="Returns server info, connected devices, and supported features for client auto-configuration.",
            inputSchema={"type": "object", "properties": {}},
        ),
        # ---- Core interaction ----
        Tool(
            name="tap",
            description="Tap (x,y). Appends a compact before/after UI diff by default, so you rarely need to re-read the tree.",
            inputSchema={
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X coordinate"},
                    "y": {"type": "integer", "description": "Y coordinate"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["x", "y"],
            },
        ),
        Tool(
            name="swipe",
            description="Swipe (x1,y1)->(x2,y2). Appends the UI change by default.",
            inputSchema={
                "type": "object",
                "properties": {
                    "x1": {"type": "integer"}, "y1": {"type": "integer"},
                    "x2": {"type": "integer"}, "y2": {"type": "integer"},
                    "duration_ms": {"type": "integer", "description": "Swipe duration in ms (default 300)"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["x1", "y1", "x2", "y2"],
            },
        ),
        Tool(
            name="scroll",
            description="Semantic scroll in a container; reports if content moved. Prefer over swipe.",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "description": "Content direction to scroll"},
                    "container": {"type": "string", "description": "Container bounds; omit for viewport"},
                    "percentage": {"type": "number", "description": "Fraction of container (default 0.85)"},
                    "speed": {"type": "string", "enum": ["slow", "normal", "fast"], "description": "Swipe speed (default normal)"},
                    "anchor": {"type": "string", "enum": ["top-left", "top", "top-right", "left", "center", "right", "bottom-left", "bottom", "bottom-right"], "description": "Swipe start (default center)"},
                    "diff": {"type": "boolean", "description": "Append UI diff (default true)"},
                },
                "required": ["direction"],
            },
        ),
        Tool(
            name="tap_text",
            description="Tap an element by label (resolves the clickable ancestor). Errors on ambiguity; then use tap(x,y).",
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Visible label to tap, e.g. 'Join Restaurant', 'Tables', 'Go to Shifts'"},
                    "index": {"type": ["integer", "string"], "description": "1-based, 'first', 'last' or negative from end"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["label"],
            },
        ),
        Tool(
            name="scroll_to_text",
            description="Scroll until label visible; optionally tap.",
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Label to find"},
                    "index": {"type": ["integer", "string"], "description": "1-based, 'first', 'last' or negative from end"},
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "description": "Scroll direction (default down)"},
                    "max_scrolls": {"type": "integer", "description": "Max scroll steps (default 8)"},
                    "container": {"type": "string", "description": "Container bounds '[x1,y1][x2,y2]'. Omit for viewport."},
                    "percentage": {"type": "number", "description": "Fraction per step (0.0-1.0, default 0.85)"},
                    "tap": {"type": "boolean", "description": "Tap once found (default false)"},
                },
                "required": ["label"],
            },
        ),
        Tool(
            name="scroll_to_end",
            description="Scroll to list end; return last visible rows.",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "description": "Scroll direction (default down)"},
                    "max_scrolls": {"type": "integer", "description": "Max scroll steps (default 15)"},
                    "container": {"type": "string", "description": "Container bounds '[x1,y1][x2,y2]'. Omit for viewport."},
                    "percentage": {"type": "number", "description": "Fraction per step (0.0-1.0, default 0.85)"},
                },
            },
        ),
        Tool(
            name="set_text_in",
            description="Focus a field by label/placeholder, then type. One call instead of tap + set_text.",
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Field label or placeholder text"},
                    "index": {"type": ["integer", "string"], "description": "1-based, 'first', 'last' or negative from end"},
                    "value": {"type": "string", "description": "Text to type"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["label", "value"],
            },
        ),
        Tool(
            name="tap_any",
            description="Tap the first of several labels that resolves uniquely.",
            inputSchema={
                "type": "object",
                "properties": {
                    "labels": {"type": "array", "items": {"type": "string"}, "description": "Candidate labels, tried in order"},
                    "index": {"type": ["integer", "string"], "description": "1-based, 'first', 'last' or negative from end"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["labels"],
            },
        ),
        Tool(
            name="get_ui_tree",
            description="UI hierarchy as markdown tree (bounds, ids, text, flags). extended merges scroll positions; format=xml dumps raw; format=objects returns structured JSON for programmatic access.",
            inputSchema={
                "type": "object",
                "properties": {
                    "format": {"type": "string", "enum": ["markdown", "xml", "summary", "objects"], "description": "Output format (default: markdown)"},
                    "extended": {"type": "boolean", "description": "If true, scroll all content and return merged tree (default: false)"},
                    "max_scrolls": {"type": "integer", "description": "Max scroll attempts (default 15, with extended)"},
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "description": "Direction to explore (default down, with extended)"},
                    "percentage": {"type": "number", "description": "Scroll distance per step (default 0.6, with extended)"},
                },
            },
        ),
        Tool(
            name="long_press",
            description="Long-press (x,y) for duration_ms. Appends the UI change by default.",
            inputSchema={
                "type": "object",
                "properties": {
                    "x": {"type": "integer"}, "y": {"type": "integer"},
                    "duration_ms": {"type": "integer", "description": "Press duration in ms (default 1000)"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["x", "y"],
            },
        ),
        Tool(
            name="tap_and_verify",
            description="Tap, wait, assert: dialog open/closed, element present/absent, activity match. Compact report; full tree with return_tree.",
            inputSchema={
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X coordinate"},
                    "y": {"type": "integer", "description": "Y coordinate"},
                    "wait_ms": {"type": "integer", "description": "Wait after tap for UI to settle (default: 2000)"},
                    "expect": {"type": "object", "description": "Optional expectations to verify."},
                    "return_tree": {"type": "boolean", "description": "Include full after-state view tree (default: false)"},
                },
                "required": ["x", "y"],
            },
        ),
        # ---- Text entry ----
        Tool(
            name="set_text",
            description="Type text: clear, type, dismiss keyboard. label= focuses that field first. ASCII only (accents stripped).",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to input"},
                    "label": {"type": "string", "description": "Focus this field first (placeholder or label above it)"},
                    "index": {"type": ["integer", "string"], "description": "1-based, 'first', 'last' or negative from end"},
                    "clear_text": {"type": "boolean", "description": "Whether to clear existing content first (default: true)"},
                    "hide_keyboard": {"type": "boolean", "description": "Whether to dismiss keyboard overlay (default: true)"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["text"],
            },
        ),
        Tool(
            name="press_key",
            description="Press a key by name (BACK, HOME, ENTER, ...) or keycode.",
            inputSchema={
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Key name (BACK, HOME, MENU, ENTER, DELETE, TAB, SPACE, DPAD_UP/DOWN/LEFT/RIGHT, VOLUME_UP/DOWN, POWER) or numeric keycode"},
                    "diff": {"type": "boolean", "description": "Append the UI diff (default true; false = just the one-line result)"},
                },
                "required": ["key"],
            },
        ),
        # ---- Inspection ----
        Tool(
            name="screenshot",
            description="PNG screenshot with pending annotations burned in. ~120 KB at 1080p; scale=0.5 is enough for layout checks.",
            inputSchema={
                "type": "object",
                "properties": {
                    "scale": {"type": "number", "description": "Resize factor 0.1-1.0 (default: 1.0)"},
                },
            },
        ),
        Tool(
            name="view_tree_xml",
            description="Dump the raw uiautomator XML. ~6x larger than get_ui_tree for the same "
            "screen; use it only when you need attributes the tree drops. Capped by max_bytes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "max_bytes": {"type": "integer", "description": "Truncate the XML above this many bytes (default: 12000, 0 = no cap)"},
                },
            },
        ),
        Tool(
            name="get_window_info",
            description="Window stack: dialogs, keyboard, dimmed layers, z-order.",
            inputSchema={"type": "object", "properties": {}},
        ),
        # ---- Element search ----
        Tool(
            name="find_element",
            description="Exact resource-id lookup; returns the element and its clickable ancestor.",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Resource ID, e.g. com.example:id/login_button"},
                    "text": {"type": "string", "description": "Visible text on the element"},
                    "content_desc": {"type": "string", "description": "Content description (accessibility label)"},
                },
            },
        ),
        Tool(
            name="search_elements",
            description="Find elements matching ALL criteria; compact lines, limit=10, detail=true for full records.",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Visible text (substring, case-insensitive)"},
                    "id": {"type": "string", "description": "resource-id substring"},
                    "content_desc": {"type": "string", "description": "content-desc substring"},
                    "class_type": {"type": "string", "description": "button, text, input, image, ..."},
                    "clickable": {"type": "boolean", "description": "Filter by clickable state"},
                    "enabled": {"type": "boolean", "description": "Filter by enabled state"},
                    "limit": {"type": "integer", "description": "Max matches (default 10, 0 = all)"},
                    "detail": {"type": "boolean", "description": "Full records instead of compact lines"},
                    "click": {"type": "boolean", "description": "Tap if exactly one match"},
                },
            },
        ),
        Tool(
            name="wait_for_element",
            description="Poll until an element appears; returns its center and metadata.",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Resource ID substring to wait for"},
                    "text": {"type": "string", "description": "Visible text substring to wait for (case-insensitive)"},
                    "content_desc": {"type": "string", "description": "Content description substring to wait for"},
                    "timeout_ms": {"type": "integer", "description": "Max wait time in ms (default 30000)"},
                },
            },
        ),
        # ---- Activity / Device info ----
        Tool(
            name="get_current_activity",
            description="Focused activity name (prefer get_screen_description).",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_device_info",
            description="Model, SDK level, resolution, density.",
            inputSchema={"type": "object", "properties": {}},
        ),
        # ---- APK / App management ----
        Tool(
            name="install_apk",
            description="Install an APK, wake, launch and wait until it is foreground; returns the activity. Reports package_unresolved/uninstall_error instead of silently skipping.",
            inputSchema={
                "type": "object",
                "properties": {
                    "apk_path": {"type": "string", "description": "Absolute path to the .apk file"},
                    "launch": {"type": "boolean", "description": "Launch main activity after install (default: true)"},
                    "wipe_data": {"type": "boolean", "description": "Clear app data before first launch (default: false)"},
                    "force_reinstall": {"type": "boolean", "description": "Uninstall existing version first (default: true)"},
                    "wait_for_ready_ms": {"type": "integer", "description": "Max time to wait for the app to reach the foreground (default: 15000)"},
                },
                "required": ["apk_path"],
            },
        ),
        Tool(
            name="launch_package",
            description="Launch an app's main activity.",
            inputSchema={
                "type": "object",
                "properties": {"package_name": {"type": "string", "description": "Android package name"}},
                "required": ["package_name"],
            },
        ),
        Tool(
            name="force_stop_app",
            description="Force-stop an app.",
            inputSchema={
                "type": "object",
                "properties": {"package_name": {"type": "string", "description": "Android package name"}},
                "required": ["package_name"],
            },
        ),
        Tool(
            name="clear_app_data",
            description="Wipe an app's data: databases, prefs, cache.",
            inputSchema={
                "type": "object",
                "properties": {"package_name": {"type": "string", "description": "Android package name"}},
                "required": ["package_name"],
            },
        ),
        # ---- Annotations ----
        Tool(
            name="annotate",
            description="Place a toast/bubble annotation on future screenshots at (x, y). "
            "Appears for duration_screenshots captures, then auto-removes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "message": {"type": "string", "description": "Text to display"},
                    "x": {"type": "integer", "description": "X position"},
                    "y": {"type": "integer", "description": "Y position"},
                    "level": {"type": "string", "enum": ["info", "warn", "error"], "description": "Bubble style (default: info)"},
                    "duration_screenshots": {"type": "integer", "description": "How many screenshots to appear on (default: 3)"},
                },
                "required": ["message", "x", "y"],
            },
        ),
        Tool(
            name="annotate_box",
            description="Draw a labelled box on future screenshots.",
            inputSchema={
                "type": "object",
                "properties": {
                    "x1": {"type": "integer"}, "y1": {"type": "integer"},
                    "x2": {"type": "integer"}, "y2": {"type": "integer"},
                    "label": {"type": "string", "description": "Label for the box"},
                    "color": {"type": "string", "description": "Color name or hex (default: red)"},
                },
                "required": ["x1", "y1", "x2", "y2", "label"],
            },
        ),
        Tool(
            name="annotate_arrow",
            description="Draw an arrow + label on future screenshots.",
            inputSchema={
                "type": "object",
                "properties": {
                    "from_x": {"type": "integer"}, "from_y": {"type": "integer"},
                    "to_x": {"type": "integer"}, "to_y": {"type": "integer"},
                    "label": {"type": "string", "description": "Label for the arrow"},
                },
                "required": ["from_x", "from_y", "to_x", "to_y", "label"],
            },
        ),
        Tool(
            name="clear_annotations",
            description="Remove all pending screenshot annotations.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="get_annotations",
            description="List pending screenshot annotations.",
            inputSchema={"type": "object", "properties": {}},
        ),
        # ---- Emulator lifecycle ----
        Tool(
            name="setup_emulator",
            description="One-call session setup: lease check, boot, optional APK.",
            inputSchema={
                "type": "object",
                "properties": {
                    "apk_path": {"type": "string", "description": "Optional: absolute path to an APK to pre-install."},
                },
            },
        ),
        Tool(
            name="list_devices",
            description="All ADB devices with type, model, state and lease; marks the one this session targets.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="discover_wireless_adb",
            description="Find and connect a phone's wireless-debugging port by IP (mDNS, then port scan). Use when list_devices is empty but you know the IP.",
            inputSchema={
                "type": "object",
                "properties": {
                    "ip": {"type": "string", "description": "Phone IP, e.g. '192.168.0.200'"},
                    "port_start": {"type": "integer", "description": "Scan range start (default 32768)"},
                    "port_end": {"type": "integer", "description": "Scan range end (default 61000)"},
                    "timeout_per_port": {"type": "number", "description": "Connect timeout per port in seconds (default 0.1)"},
                    "try_mdns": {"type": "boolean", "description": "Try mDNS discovery first (default true)"},
                },
                "required": ["ip"],
            },
        ),
        Tool(
            name="select_device",
            description="Pick the device this session targets (acquires its lease; blocks up to ~30 s in a FIFO queue).",
            inputSchema={
                "type": "object",
                "properties": {
                    "serial": {"type": "string", "description": "Device serial from list_devices, e.g. '30ac0fe', '192.168.0.200:41233', or 'emulator-5554'."},
                },
                "required": ["serial"],
            },
        ),
        Tool(
            name="start_emulator",
            description="Boot an emulator AVD with the Android SDK (or the EMULATOR_API_URL service).",
            inputSchema={
                "type": "object",
                "properties": {
                    "avd": {"type": "string", "description": "AVD name. Default EMULATOR_AVD, or the only AVD."},
                    "session_name": {"type": "string", "description": "Name for this emulator instance (EMULATOR_API_URL service only)."},
                },
            },
        ),
        Tool(
            name="stop_emulator",
            description="Stop the emulator.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="unlock_emulator",
            description="Force-release this session's device lease (use after another session crashed).",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="dismiss_system_dialogs",
            description="Dismiss System UI ANR/overlay dialogs.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="disable_animations",
            description="Disable window, transition and animator animations.",
            inputSchema={"type": "object", "properties": {}},
        ),
        # ---- Compose PIN entry ----
        Tool(
            name="input_pin",
            description="Tap a numeric PIN on a 3x4 numpad (bypasses IME and input text).",
            inputSchema={
                "type": "object",
                "properties": {
                    "pin": {"type": "string", "description": "Numeric PIN to enter (digits only)"},
                    "grid_center_x": {"type": "integer", "description": "X center of the numpad grid (auto-detected if omitted)"},
                    "grid_center_y": {"type": "integer", "description": "Y center of the numpad grid (auto-detected if omitted)"},
                    "key_size": {"type": "integer", "description": "Approximate key width/height in pixels (default: 100)"},
                },
                "required": ["pin"],
            },
        ),
        # ---- USB Device Management ----
        Tool(
            name="wake_device",
            description="Wake the screen and dismiss the keyguard (no password).",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="sleep_device",
            description="Screen off via the POWER key.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="shutdown_device",
            description="Full power off (adb reboot -p). Needs a physical button to come back.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="device_status",
            description="Battery, screen state, Wi-Fi and ADB health.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="keep_screen_on",
            description="Extend the screen timeout for this session (default 300 s).",
            inputSchema={
                "type": "object",
                "properties": {
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Screen timeout in seconds (default 300). 0 = never sleep.",
                    },
                },
            },
        ),
        Tool(
            name="restore_screen_timeout",
            description="Restore the screen timeout saved by keep_screen_on.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="lower_brightness",
            description="Set brightness to minimum (OLED-safe, saves power).",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="restore_brightness",
            description="Restore brightness and auto-brightness saved by lower_brightness.",
            inputSchema={"type": "object", "properties": {}},
        ),

        # ---- Logcat Search ----
        Tool(
            name="search_logcat",
            description="Filter logcat by package (auto PID), level, tag, keyword. lines=50 default; clear_first for new lines only.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string", "description": "Package name; PID auto-resolved."},
                    "level": {"type": "string", "enum": ["V", "D", "I", "W", "E", "F"], "description": "Min level: V/D/I/W/E/F (default: all)."},
                    "tag": {"type": "string", "description": "Tag substring, e.g. ActivityManager."},
                    "keyword": {"type": "string", "description": "Keyword in message body (case-insensitive)."},
                    "lines": {"type": "integer", "description": "Max lines (default: 50, max: 2000)."},
                    "clear_first": {"type": "boolean", "description": "Clear buffer first, capture only new lines."},
                    "timeout_seconds": {"type": "integer", "description": "clear_first: wait seconds before capture (default 5)."},
                },
            },
        ),
        Tool(
            name="clear_logcat",
            description="Clear the logcat buffer, so the next capture shows only what happens next.",
            inputSchema={"type": "object", "properties": {}},
        ),

        # ---- Screen Description ----
        Tool(
            name="get_screen_description",
            description="Screen summary: title, tabs, labels, actions, toggles, dialogs. Cheapest way to see what is on screen.",
            inputSchema={"type": "object", "properties": {}},
        ),

        # ---- Raw ADB ----
        Tool(
            name="adb_shell",
            description="Escape hatch: raw adb shell. Only when no MCP tool covers it; say why.",
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "ADB shell command to run (e.g. 'dumpsys battery'). Do NOT include 'adb shell' prefix."},
                    "reason": {"type": "string", "description": "REQUIRED: Why are you using raw ADB instead of an MCP tool?"},
                    "timeout": {"type": "integer", "description": "Command timeout in seconds (default: 15, max: 60)"},
                },
                "required": ["command", "reason"],
            },
        ),
        Tool(
            name="run_flow",
            description="Run a flow (YAML script) by name or path, with inputs. Per-step report.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path_or_name": {"type": "string", "description": "Flow path or bare name"},
                    "inputs": {"type": "object", "description": "Values for the flow inputs"},
                    "artifacts_dir": {"type": "string", "description": "Screenshot/log dir (default: per-run)"},
                    "resume_from": {"type": "integer", "description": "Resume from this step index"},
                    "recovery_action": {"type": "object", "description": "{action, params} applied before retrying"},
                    "test_patch": {"type": "array", "description": "Patch ops applied to the in-memory flow for this run only (the file is never written). In a suite, give step_path [piece, step] alone (no step_index) to target a step inside a piece"},
                    "recovery_context": {"type": "object", "description": "recovery_context from a needs_recovery result (carries vars captured so far)"},
                },
                "required": ["path_or_name"],
            },
        ),
        Tool(
            name="run_flow_with_recovery",
            description="Run a flow with AI-in-the-loop recovery. On needs_recovery, call again with the result's recovery_context + recovery_action/test_patch to resume. Patches are run-only (file never written); the iteration cap is server-side.",
            inputSchema=_schema(
                ["path_or_name"],
                path_or_name={"type": "string", "description": "Flow path or bare name"},
                recovery_context={"type": "object", "description": "recovery_context from previous needs_recovery result (pass unchanged)"},
                max_iterations={"type": "integer", "description": "Max recovery resumes (default 5, hard max 10); enforced server-side"},
                recovery_action={"type": "object", "description": "Recovery action: {action: tap|scroll_to|set_text|press_key|tap_any|swipe|wait|skip, params: {...}}"},
                test_patch={"type": "array", "items": {"type": "object"}, "description": "Patch ops {op, step_index, ...}: replace_step (step), update_step (fields), insert_step (step, before?), remove_step, skip_step. In a suite, give step_path [piece, step] alone, without step_index (sending both is an error), to edit a step inside a piece"},
            ),
        ),
        Tool(
            name="list_flows",
            description="Flow index across the search dirs (or only dir): inputs, outputs, starts_on/ends_on, uses, steps, suite. Reads files only.",
            inputSchema={"type": "object", "properties": {"dir": {"type": "string", "description": "Folder to index instead of the search dirs (recursive)"}}},
        ),
        Tool(
            name="validate_flow",
            description="Dry-run parse + schema check of a flow.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Flow file path or bare name"},
                },
                "required": ["path"],
            },
        ),
        Tool(
            name="new_flow",
            description="Scaffold an empty flow file to fill in.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Flow name (used as the file name)"},
                    "goal": {"type": "string", "description": "Short description of what the flow does"},
                    "out_dir": {"type": "string", "description": "Directory to create the flow in (default: ~/.android-automation/flows)"},
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="run_as_sqlite3",
            description="Run SQL or dot-commands on an app database via run-as sqlite3.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package_name": {"type": "string", "description": "The Android package name of the app (e.g. 'com.example.app')."},
                    "database": {"type": "string", "description": "The database name or path inside the app sandbox (e.g., 'databases/app.db' or just 'app.db')."},
                    "query": {"type": "string", "description": "The SQL query or dot-command to run (e.g. 'SELECT * FROM users;', '.tables', '.schema')."},
                    "timeout": {"type": "integer", "description": "Command timeout in seconds (default: 15, max: 60)"},
                },
                "required": ["package_name", "database", "query"],
            },
        ),
        Tool(
            name="get_recovery_screenshot",
            description="Last resort visual check (WebView, canvas, games). Prefer the tree/description; UI tree is opt-in.",
            inputSchema={
                "type": "object",
                "properties": {
                    "include_ui_tree": {"type": "boolean", "description": "Also return a UI tree summary (default: false — this tool is a last resort)"},
                },
            },
        ),
    ]
    return _tools


def profile_tool_names(profile: str) -> list[str]:
    """Names advertised under a profile ('full' or 'lean'), from the real lists."""
    return sorted(d.name for d in _apply_surface(_build_tool_defs(), profile))


@server.list_tools()
async def list_tools():
    """Return all MCP tool definitions."""
    return _apply_surface(_build_tool_defs())


# ── Auto-wake: tools that need the screen to be on ─────────────────────────

_SCREEN_DEPENDENT_TOOLS = frozenset({
    "screenshot", "get_recovery_screenshot", "tap", "swipe", "scroll", "long_press", "tap_and_verify",
    "set_text", "press_key", "input_pin",
    "get_ui_tree", "view_tree_xml", "get_window_info", "get_screen_description",
    "search_elements", "find_element", "wait_for_element",
    "get_current_activity",
    "annotate", "annotate_box", "annotate_arrow", "clear_annotations", "get_annotations",
    "install_apk", "launch_package", "start_activity",
})


# ── Tool dispatcher ──────────────────────────────────────────────────────


_FLOW_TOOLS = ("run_flow", "run_flow_with_recovery")


def _flow_result_failed(name: str, result: list) -> bool:
    """True when a flow tool reports `ok: false`, so MCP sets `isError`.

    A `needs_recovery` hand-back is a request for input, not a failure.
    """
    if name not in _FLOW_TOOLS or not result:
        return False
    try:
        data = json.loads(getattr(result[0], "text", "") or "")
    except (ValueError, TypeError):
        return False
    return (isinstance(data, dict) and data.get("ok") is False
            and data.get("status") != "needs_recovery")


def _finalize_payload(name: str, result: list, started: float) -> list:
    """Cap oversized text results, then account for what was returned.

    A tool result lives in the transcript for the rest of the session, so an
    unbounded handler output is paid for on every following turn. Truncation is
    never silent: the result carries a footer and the log records it even when
    payload logging is off.
    """
    try:
        total = 0
        truncated = False
        out: list = []
        for item in result or []:
            if isinstance(item, dict):  # tolerate plain MCP dicts
                item = tools.TextContent(type="text", text=item.get("text", ""))
            text = getattr(item, "text", None)
            if isinstance(text, str):
                cap = payload.cap_text(text, tool=name)
                total += cap.kept_bytes
                if cap.truncated:
                    truncated = True
                    item = tools.TextContent(type="text", text=cap.text)
            out.append(item)

        payload.record(name, total, truncated)
        if config.LOG_PAYLOADS or truncated:
            elapsed_ms = int((time.time() - started) * 1000)
            _log("INFO",
                 f"payload tool={name} bytes={total} truncated={truncated} "
                 f"elapsed_ms={elapsed_ms}")
        return out
    except Exception as exc:  # never break a tool call over accounting
        _log("WARNING", f"payload accounting failed for {name}: {exc}")
        return result


def _request_meta() -> dict | None:
    """The `_meta` of the MCP request being handled, if there is one.

    Outside a request (unit tests calling call_tool directly) there is no
    request context — that simply means "unidentified caller".
    """
    try:
        ctx = server.request_context
    except LookupError:
        return None
    meta = getattr(ctx, "meta", None)
    if meta is None:
        params = getattr(getattr(ctx, "request", None), "params", None)
        meta = getattr(params, "meta", None)
    if meta is None:
        return None
    if isinstance(meta, dict):
        return meta
    extra = getattr(meta, "model_extra", None)
    if isinstance(extra, dict):
        return extra
    dump = getattr(meta, "model_dump", None)
    if callable(dump):
        try:
            return dump(by_alias=True)
        except Exception:
            return None
    return None


def _caller_session_key() -> str | None:
    """Which client session sent this call.

    OpenCode sends the session id in `_meta["ai.opencode/sessionID"]` on every
    tools/call; generic MCP clients should use `_meta["mcp/sessionId"]`.
    Without a recognized session ID, the call is treated as an unidentified caller
    and MUST pass serial= on every tool call (or set ANDROID_SERIAL /
    ANDROID_AUTOMATION_PIN_DEVICE).
    """
    return session_scope.session_key_from_meta(_request_meta())


def _destructive_action(name: str, arguments: dict) -> str:
    """Name the data-destructive operation this call performs, if any."""
    if name == "install_apk":
        if arguments.get("wipe_data"):
            return "install_apk wipe_data"
        if arguments.get("force_reinstall", True):
            return "install_apk force_reinstall"
        return ""
    if name == "clear_app_data":
        return "app clear_data"
    if name == "app" and str(arguments.get("action") or "").strip().lower() == "clear_data":
        return "app clear_data"
    return ""


_FLOW_RUN_TOOLS = frozenset({"run_flow", "run_flow_with_recovery"})


def _offline_reply(exc: BaseException) -> list:
    err = errors.get_error("DEVICE_OFFLINE")
    return [{"type": "text", "text": to_json({
        "code": err.code,
        "message": str(exc),
        "remediation": err.remediation,
        "context": {"exception_type": type(exc).__name__},
    })}]


@server.call_tool()
async def call_tool(name: str, arguments: dict):
    """Dispatch tool calls to registered handlers."""
    started = time.time()
    route_token = None
    scope_token = session_scope.begin_call(_caller_session_key())
    cache_token = dev.begin_call_cache()
    try:
        # Per-call device routing: a `serial` argument aims this whole
        # call — handler, auto-wake, nested flow/test steps — at that device,
        # without touching any session's selection.
        # select_device's `serial` is the selection target, not a route.
        route = str(arguments.get("serial") or "").strip()
        if route and name != "select_device":
            route_token = dev.set_route_serial(route)

        # Irreversible calls must not use an implicit device — they require
        # either a serial= argument, a session ID with a prior select_device(),
        # or ANDROID_SERIAL / ANDROID_AUTOMATION_PIN_DEVICE env var.
        # Checked before the auto-wake below touches any device.
        destructive = _destructive_action(name, arguments)
        if destructive:
            dev.require_explicit_device(destructive)

        # Flow runs take device leases before their handler runs (the
        # auto-wake and first-call session init below). The scope records
        # every lease acquired in this call and releases it when it ends; a
        # lease held before the call is a heartbeat and stays held (#57).
        lease_scope = dev.run_lease_scope() if name in _FLOW_RUN_TOOLS else nullcontext()
        with lease_scope:
            # Lazy-init session on first tool call
            if not _session_initialized and name not in ("list_devices", "adb_shell"):
                await _ensure_session()

            # Auto-wake device if screen-dependent tool and screen is off
            if name in _SCREEN_DEPENDENT_TOOLS:
                try:
                    dev.ensure_screen_awake()
                except Exception:
                    pass  # Best-effort — don't block the actual tool call

            if name not in ("screenshot", "list_devices", "adb_shell"):
                activity = dev.cached_activity()
                target = dev.active_serial() or "auto"
                session_key = session_scope.current_key()
                session_desc = session_key if session_key else "unidentified"
                _log("INFO", f"Tool called: {name}({json.dumps({k: v for k, v in arguments.items() if k != 'reason'}, default=str)}) [device={target} activity={activity} session={session_desc}]")

            if name in HANDLERS:
                handler, _ = HANDLERS[name]
                out = _finalize_payload(name, handler(arguments), started)
                if _flow_result_failed(name, out):
                    return types.CallToolResult(content=out, isError=True)
                return out
            return [{"type": "text", "text": f"Unknown tool: {name}"}]

    except errors.MCPError as exc:
        _log("WARN", f"Tool '{name}' error [{exc.code}]: {exc.message}")
        return _finalize_payload(name, [{"type": "text", "text": to_json(exc.to_dict())}], started)
    except session_scope.SessionDeviceError as exc:
        _log("WARN", f"Tool '{name}' refused: {exc}")
        return _finalize_payload(name, [{"type": "text", "text": to_json({
            "code": "SESSION_REQUIRED",
            "message": str(exc),
            "remediation": "Set mcp/sessionId in _meta (OpenCode) or pass serial= on each call (Claude Desktop, Cursor)",
            "context": {"attached_sessions": exc.attached_sessions, "selections": exc.selections},
        })}], started)
    except dev.ImplicitDeviceRefusedError as exc:
        _log("WARN", f"Tool '{name}' refused: implicit device for '{exc.action}'")
        return _finalize_payload(name, [{"type": "text", "text": to_json({
            "code": "SESSION_REQUIRED",
            "message": f"Implicit device not allowed for {exc.action}",
            "remediation": "Pass serial= on the call, or call select_device() first if using a session, or set ANDROID_SERIAL",
            "context": {"action": exc.action},
        })}], started)
    except dev.DeviceBusyError as exc:
        _log("WARN", f"Tool '{name}' blocked on busy device {exc.serial} "
             f"(queue position {exc.queue_position})")
        busy = exc.to_dict()
        busy["code"] = "DEVICE_BUSY"
        busy["message"] = str(exc)
        busy["remediation"] = f"Wait for lease to expire, or use a different device. Queue position: {exc.queue_position}"
        return _finalize_payload(name, [{"type": "text", "text": to_json(busy)}], started)
    except dev.PinnedDeviceError as exc:
        _log("WARN", f"Tool '{name}' refused: process pinned to {exc.pinned}, "
             f"call targeted {exc.requested}")
        return _finalize_payload(name, [{"type": "text", "text": to_json({
            "code": "PINNED_MISMATCH",
            "message": f"Server pinned to {exc.pinned}, call targeted {exc.requested}",
            "remediation": "Run a separate MCP instance per device, or use the correct serial",
            "context": {"pinned": exc.pinned, "requested": exc.requested},
        })}], started)
    except DeviceUnreachable as exc:
        _log("WARN", f"Tool '{name}' device unreachable: {exc}")
        return _finalize_payload(name, _offline_reply(exc), started)
    except Exception as exc:
        if is_device_unreachable(exc):
            # A device lost mid-call fails on the command itself (#35).
            _log("WARN", f"Tool '{name}' device unreachable: {exc}")
            return _finalize_payload(name, _offline_reply(exc), started)
        activity = dev.cached_activity()
        _log("ERROR", f"Tool '{name}' failed: {type(exc).__name__}: {exc} [activity={activity}]")
        return _finalize_payload(name, [{"type": "text", "text": to_json({
            "code": "INTERNAL_ERROR",
            "message": f"{type(exc).__name__}: {exc}",
            "remediation": "Check server logs for details. Report if persistent.",
            "context": {"exception_type": type(exc).__name__},
        })}], started)
    finally:
        if route_token is not None:
            dev.reset_route_serial(route_token)
        session_scope.end_call(scope_token)
        dev.end_call_cache(cache_token)


# ── Entry point ──────────────────────────────────────────────────────────


def _guard_stdout() -> int:
    """Keep fd 1 (the JSON-RPC channel) out of reach of every other writer.

    For a stdio MCP server, stdout IS the protocol: one stray non-JSON byte
    and the client tears the connection down (#27 — adbutils' install()
    dprinted "push/install/successfully" lines into the stream until
    OpenCode killed the transport: 66 "Invalid MCP stdio message" errors,
    then BrokenResourceError, exit code 1, tools dead until restart).

    Keep a private duplicate of the protocol pipe for the SDK, then point
    fd 1 — inherited by every subprocess, e.g. adbutils' uncaptured
    `adb start-server` spawn — and sys.stdout (Python print) at stderr,
    where stray output is harmless and still visible for triage.
    """
    try:
        sys.stdout.flush()
    except Exception:
        pass
    proto_fd = os.dup(1)      # private duplicate of the protocol pipe
    os.dup2(2, 1)             # fd 1 → stderr for this process and its children
    sys.stdout = sys.stderr   # Python-level print() → stderr as well
    _log("INFO", f"stdio guard: protocol on fd {proto_fd}; fd 1 + print() now go to stderr")
    return proto_fd


async def main():
    proto_fd = _guard_stdout()
    protocol_stream = anyio.wrap_file(TextIOWrapper(os.fdopen(proto_fd, "wb"), encoding="utf-8"))
    try:
        async with stdio_server(stdout=protocol_stream) as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        _log("INFO", "MCP session ended — server stopping")
