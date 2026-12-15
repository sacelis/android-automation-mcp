"""Regression tests for per-call device routing (#29).

The original bug: the active device was a process-global, but OpenCode shares
one MCP process per directory across concurrent sessions — so session A's
select_device steered session B's tool calls (each switch also released the
other's lease and reset the shared connection handle mid-flight).

The fix: every tool accepts an optional `serial`; the dispatcher pins the
call's execution to it via a ContextVar that every get_device() resolves
through. Routed calls never mutate the process default. A pinned process
(ANDROID_AUTOMATION_PIN_DEVICE) accepts only its pin.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation import config, device as dev, server, tools, session_scope


# ---------------------------------------------------------------------------
# Fixtures: hermetic device state
# ---------------------------------------------------------------------------

class FakeDevice:
    def __init__(self, serial: str, screen_timeout="60000",
                 brightness="141", brightness_mode="1"):
        self.serial = serial
        self.shell_log: list[str] = []
        self._responses = {
            "settings get system screen_off_timeout": screen_timeout,
            "settings get system screen_brightness": brightness,
            "settings get system screen_brightness_mode": brightness_mode,
        }

    def shell(self, cmd, timeout=None):
        self.shell_log.append(cmd)
        return self._responses.get(cmd, "")


@pytest.fixture(autouse=True)
def clean_device_state(monkeypatch, tmp_path):
    """Isolate every test from the module-level device state and the lease dir."""
    saved = (
        dict(dev._device_cache), dict(dev._original_screen_timeout),
        dict(dev._original_brightness), dict(dev._original_brightness_mode),
        set(dev._held_serials), dict(dev._activity_cache),
    )
    dev._device_cache.clear()
    dev._original_screen_timeout.clear()
    dev._original_brightness.clear()
    dev._original_brightness_mode.clear()
    dev._held_serials.clear()
    dev._activity_cache.clear()
    dev._route_serial.set(None)
    monkeypatch.setattr(config, "DEVICE_SERIAL", "")
    monkeypatch.setattr(config, "EMULATOR_SERIAL", "")
    monkeypatch.setattr(config, "PINNED_SERIAL", "")
    monkeypatch.setattr(config, "DEVICE_LEASES_DIR", tmp_path / "leases")
    yield
    dev._device_cache.update(saved[0])
    dev._original_screen_timeout.update(saved[1])
    dev._original_brightness.update(saved[2])
    dev._original_brightness_mode.update(saved[3])
    dev._held_serials.update(saved[4])
    dev._activity_cache.update(saved[5])
    dev._route_serial.set(None)


@pytest.fixture
def fake_resolution(monkeypatch):
    """get_device() without any real ADB: record what it resolved and target."""
    calls: dict = {"acquired": [], "ensured": []}

    def fake_acquire(serial, wait=True, timeout=None):
        calls["acquired"].append(serial)
        return {"acquired": True, "status": "acquired", "serial": serial,
                "method": "immediate", "queue_position": None,
                "holder_pid": None, "holder_idle_seconds": None,
                "waited_seconds": 0.0}

    def fake_ensure(serial, set_default=True):
        calls["ensured"].append((serial, set_default))
        dev._device_types[serial] = "usb"
        return FakeDevice(serial)

    monkeypatch.setattr(dev, "acquire_lease", fake_acquire)
    monkeypatch.setattr(dev, "ensure_device", fake_ensure)
    return calls


# ---------------------------------------------------------------------------
# get_device routing
# ---------------------------------------------------------------------------

def test_route_steers_the_call_without_touching_the_default(fake_resolution):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(config, "DEVICE_SERIAL", "phone-1")
    try:
        token = dev.set_route_serial("emulator-9")
        device = dev.get_device()
        assert device.serial == "emulator-9"
        assert fake_resolution["ensured"] == [("emulator-9", False)]
        # THE regression (#29): a routed call must not steer the default that
        # other sessions sharing this process target.
        assert config.DEVICE_SERIAL == "phone-1"
        dev.reset_route_serial(token)
        assert dev.route_serial() is None
    finally:
        monkeypatch.undo()


def test_explicit_serial_argument_routes_the_call(fake_resolution):
    token = dev.set_route_serial("phone-1")  # another session's route is live
    try:
        device = dev.get_device("emulator-9")  # ... but THIS call says emulator
        assert device.serial == "emulator-9"
        assert fake_resolution["ensured"] == [("emulator-9", False)]
    finally:
        dev.reset_route_serial(token)


def test_default_path_still_sets_the_process_default(fake_resolution):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(config, "DEVICE_SERIAL", "phone-1")
    try:
        device = dev.get_device()
        assert device.serial == "phone-1"
        assert fake_resolution["ensured"] == [("phone-1", True)]
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# Pinning (one MCP instance per device)
# ---------------------------------------------------------------------------

def test_pinned_process_refuses_other_devices(fake_resolution):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(config, "PINNED_SERIAL", "emulator-9")
    try:
        with pytest.raises(dev.PinnedDeviceError) as exc:
            dev.get_device("phone-1")
        assert exc.value.pinned == "emulator-9"
        assert exc.value.requested == "phone-1"
        # nothing was leased or connected for the refused target
        assert fake_resolution["acquired"] == []

        # no explicit target → the pin, not the (unset) default
        device = dev.get_device()
        assert device.serial == "emulator-9"
        # targeting the pin explicitly is fine too
        assert dev.get_device("emulator-9").serial == "emulator-9"
    finally:
        monkeypatch.undo()


def test_select_device_refuses_to_switch_a_pinned_process(monkeypatch):
    monkeypatch.setattr(config, "PINNED_SERIAL", "emulator-9")
    out = json.loads(tools.handle_select_device({"serial": "phone-1"})[0].text)
    assert out["code"] == "PINNED_MISMATCH"
    assert out["context"]["pinned"] == "emulator-9"
    assert "ANDROID_AUTOMATION_PIN_DEVICE" in out["message"]


def test_select_device_still_acquires_the_pin(fake_resolution):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(config, "PINNED_SERIAL", "emulator-9")
    monkeypatch.setattr(dev, "list_all_devices", lambda: [
        {"serial": "emulator-9", "type": "emulator", "state": "device"},
    ])
    monkeypatch.setattr(tools, "_fetch_device_info", lambda d: {"serial": d.serial})
    # Set up a session context for select_device
    token = session_scope.begin_call("test_session")
    try:
        out = json.loads(tools.handle_select_device({"serial": "emulator-9"})[0].text)
        assert out["status"] == "acquired"
        # set_default=False: since #31 the selection lives in the session
        # registry, not in the mutable process default other sessions read.
        assert fake_resolution["ensured"] == [("emulator-9", False)]
    finally:
        session_scope.end_call(token)
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# Dispatcher wiring: serial in the call → route for the whole call
# ---------------------------------------------------------------------------

def _fake_handler(record):
    def handler(args):
        record.append(dev.route_serial())
        return [{"type": "text", "text": "ok"}]
    return handler


def test_call_tool_routes_the_serial_argument(monkeypatch):
    monkeypatch.setattr(server, "_session_initialized", True)
    record: list = []
    monkeypatch.setitem(server.HANDLERS, "adb_shell", (_fake_handler(record), None))

    result = asyncio.run(server.call_tool(
        "adb_shell", {"command": "echo hi", "serial": "emulator-9"}))

    assert record == ["emulator-9"]          # the handler saw the route...
    assert dev.route_serial() is None         # ...and it was reset afterwards
    assert getattr(result[0], "text", "") == "ok"


def test_select_device_serial_is_a_selection_not_a_route(monkeypatch):
    monkeypatch.setattr(server, "_session_initialized", True)
    # server.call_tool reads the foreground activity; keep that off the device.
    monkeypatch.setattr(dev, "cached_activity", lambda: "")
    record: list = []
    monkeypatch.setitem(server.HANDLERS, "select_device", (_fake_handler(record), None))

    asyncio.run(server.call_tool("select_device", {"serial": "emulator-9"}))

    assert record == [None]  # select_device's serial must NOT become a route


def test_call_tool_reports_pinned_refusal(monkeypatch):
    monkeypatch.setattr(server, "_session_initialized", True)
    monkeypatch.setattr(config, "PINNED_SERIAL", "emulator-9")
    calls: list = []

    def handler(args):
        calls.append("ran")
        # Trigger the pinned check by resolving a target that differs from the pin
        from android_automation import device as _dev
        _dev.resolve_target_serial("phone-1")  # This raises PinnedDeviceError
        return [{"type": "text", "text": "ok"}]

    monkeypatch.setitem(server.HANDLERS, "adb_shell", (handler, None))

    result = asyncio.run(server.call_tool(
        "adb_shell", {"command": "echo", "serial": "phone-1"}))

    # The refusal happens at device-resolution time inside the call — the
    # handler starts, its get_device() raises, the call fails cleanly:
    assert calls == ["ran"]
    text = getattr(result[0], "text", "")
    payload = json.loads(text)
    assert payload["code"] == "PINNED_MISMATCH"
    assert payload["context"]["pinned"] == "emulator-9"
    assert dev.route_serial() is None


# ---------------------------------------------------------------------------
# Per-serial session state: two devices, each restores its own values
# ---------------------------------------------------------------------------

def test_restore_all_handles_two_devices_and_releases_leases():
    fake_a = FakeDevice("phone-1")
    fake_b = FakeDevice("emulator-9", brightness="77", brightness_mode="0")
    dev._device_cache["phone-1"] = fake_a
    dev._device_cache["emulator-9"] = fake_b

    # Session dimmed/extended both devices (as two routed callers would):
    dev.extend_screen_timeout(device=fake_a)
    dev.lower_brightness(device=fake_b)

    # Both leases are held by this process (real lock files under tmp_path):
    assert dev.acquire_lease("phone-1", wait=False)["acquired"]
    assert dev.acquire_lease("emulator-9", wait=False)["acquired"]
    assert dev._held_serials == {"phone-1", "emulator-9"}

    dev.restore_all_device_state()

    # phone-1 got ITS timeout back; emulator-9 got ITS brightness back:
    assert "settings put system screen_off_timeout 60000" in fake_a.shell_log
    assert "settings put system screen_brightness 77" in fake_b.shell_log
    assert "settings put system screen_brightness_mode 0" in fake_b.shell_log
    # the values never crossed devices:
    assert not any("screen_brightness" in c for c in fake_a.shell_log)
    assert not any("screen_off_timeout" in c for c in fake_b.shell_log)
    # state consumed and both leases released:
    assert dev._original_screen_timeout == {}
    assert dev._original_brightness == {}
    assert dev._original_brightness_mode == {}
    assert dev._held_serials == set()
    assert not (config.DEVICE_LEASES_DIR / "phone-1.lock").exists()
    assert not (config.DEVICE_LEASES_DIR / "emulator-9.lock").exists()


def test_restore_is_a_noop_when_nothing_was_touched():
    fake = FakeDevice("phone-1")
    dev._device_cache["phone-1"] = fake
    dev.restore_all_device_state()
    assert fake.shell_log == []  # no device I/O at all (the #28 gate, per-serial)
