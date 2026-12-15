"""#44: ADB reporting the device gone fails fast as error/device_unreachable."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from adbutils.errors import AdbError, AdbTimeout

from android_automation import server, view_tree
from android_automation.device_errors import DeviceUnreachable, is_device_unreachable
from android_automation.flows import engine
from android_automation.flows.models import FlowDef

GONE = "device 'emulator-5554' not found"


def _run(steps, on_error=None):
    return engine.run_flow(FlowDef(name="t", steps=steps, on_error=on_error or []))


class _Dev:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def shell(self, *a, **k):
        self.calls += 1
        raise self.exc


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    slept = []
    monkeypatch.setattr(view_tree.time, "sleep", lambda s: slept.append(s))
    return slept


def _assert_unreachable(r):
    assert r.status == "error" and r.ok is False
    assert r.failure["kind"] == "device_unreachable"
    assert GONE in r.error
    assert r.to_dict()["on_error"] == {"ran": False, "skipped_reason": "device_unreachable"}


@pytest.mark.parametrize("msg", [GONE, "device offline", "no devices/emulators found"])
def test_tree_dump_device_gone_is_error(monkeypatch, isolate, msg):
    dev = _Dev(AdbError(msg))
    monkeypatch.setattr(view_tree, "get_device", lambda: dev)
    started = time.time()
    r = _run([{"tap": {"label": "Home"}, "self_heal": False}],
             on_error=[{"log": {"message": "cleanup"}}])
    assert time.time() - started < 5
    assert r.status == "error" and r.failure["kind"] == "device_unreachable"
    assert msg in r.error
    assert r.to_dict()["on_error"]["skipped_reason"] == "device_unreachable"
    if msg == GONE:
        assert dev.calls == 1 and isolate == []  # immediate: no retries, no sleeps
    else:
        assert dev.calls == 3 and isolate == [1, 1]  # bounded transient retry


def test_tap_failure_on_gone_device_is_error(monkeypatch):
    def tap(label):
        raise AdbError(GONE)
    monkeypatch.setattr(engine, "_tap_label", tap)
    r = _run([{"tap": {"label": "Home"}}], on_error=[{"log": {"message": "cleanup"}}])
    _assert_unreachable(r)


def test_screen_condition_on_gone_device_is_error(monkeypatch):
    monkeypatch.setattr(view_tree, "get_device", lambda: _Dev(AdbError(GONE)))
    r = _run([{"assert": {"not_element": "Spinner"}}], on_error=[{"log": {"message": "x"}}])
    _assert_unreachable(r)


def test_connection_errors_are_unreachable():
    assert is_device_unreachable(ConnectionResetError("reset"))
    assert is_device_unreachable(EOFError())
    assert is_device_unreachable(AdbError("connection refused"))


def test_plain_runtime_error_is_not_unreachable():
    assert is_device_unreachable(RuntimeError("wrapped")) is False


def test_wrapped_adb_cause_is_unreachable():
    try:
        try:
            raise AdbError(GONE)
        except AdbError as e:
            raise RuntimeError("wrapped") from e
    except RuntimeError as exc:
        assert is_device_unreachable(exc)


@pytest.mark.parametrize("msg", [
    "device 'emulator-5554' offline", "device emulator-5554 offline", "device offline",
    "device unauthorized.", "device still authorizing"])
def test_offline_and_unauthorized_wordings_match(msg):
    assert is_device_unreachable(AdbError(msg))


def test_timeout_is_not_unreachable():
    import socket
    assert is_device_unreachable(socket.timeout("t")) is False
    assert is_device_unreachable(AdbTimeout("t")) is False


class _SeqDev:
    """shell() raises the queued errors in order, then serves a tree."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def shell(self, cmd, **k):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "<?xml version='1.0'?><hierarchy/>"


def test_offline_then_recovers_on_retry_2(monkeypatch, isolate):
    dev = _SeqDev([AdbError("device offline"), AdbError("device offline")])
    monkeypatch.setattr(view_tree, "get_device", lambda: dev)
    assert view_tree.get_view_xml().startswith("<?xml")
    assert isolate == [1, 1]


def test_offline_throughout_raises_after_three_calls(monkeypatch, isolate):
    dev = _Dev(AdbError("device 'emulator-5554' offline"))
    monkeypatch.setattr(view_tree, "get_device", lambda: dev)
    with pytest.raises(DeviceUnreachable, match="offline"):
        view_tree.get_view_xml()
    assert dev.calls == 3 and isolate == [1, 1]


def test_not_found_raises_after_one_call(monkeypatch, isolate):
    dev = _Dev(AdbError(GONE))
    monkeypatch.setattr(view_tree, "get_device", lambda: dev)
    with pytest.raises(DeviceUnreachable):
        view_tree.get_view_xml()
    assert dev.calls == 1 and isolate == []


def test_unauthorized_in_flow_is_error_with_message(monkeypatch):
    def tap(label):
        raise AdbError("device unauthorized.")
    monkeypatch.setattr(engine, "_tap_label", tap)
    r = _run([{"tap": {"label": "Home"}}])
    assert r.status == "error" and r.failure["kind"] == "device_unreachable"
    assert "unauthorized" in r.error


def test_call_tool_maps_device_unreachable_to_device_offline(monkeypatch):
    monkeypatch.setattr(server, "_session_initialized", True)

    def handler(args):
        raise DeviceUnreachable("device unreachable: AdbError: " + GONE)

    monkeypatch.setitem(server.HANDLERS, "adb_shell", (handler, None))
    result = asyncio.run(server.call_tool("adb_shell", {"command": "echo"}))
    payload = json.loads(getattr(result[0], "text", ""))
    assert payload["code"] == "DEVICE_OFFLINE"
    assert GONE in payload["message"]


def test_uiautomator_failure_on_live_device_stays_failed(monkeypatch):
    monkeypatch.setattr(view_tree, "get_device",
                        lambda: _Dev(AdbError("uiautomator: ERROR: could not get idle state")))
    r = _run([{"tap": {"label": "Home"}, "self_heal": False}])
    assert r.status == "failed" and r.ok is False
    assert r.failure.get("kind") in (None, "")
    assert "screen could not be read" in r.error
