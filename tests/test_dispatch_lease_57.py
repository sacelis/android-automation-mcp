"""#57: run_flow over MCP releases the leases the dispatcher acquires; unlock
without serial auto-detects; get_capabilities reports the real state."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from android_automation import config, device as dev, server, session_scope, tools
from android_automation.flows import engine

SERIAL = "emulator-5554"

FLOW_YAML = "name: lease57\nsteps:\n  - {tap: {label: Home}, self_heal: false}\n"


class _FakeDevice:
    """Stands in for the adb device; nothing on disk or on ADB is touched."""
    serial = SERIAL


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DEVICE_LEASES_DIR", tmp_path / "leases")
    monkeypatch.setattr(config, "DEVICE_SERIAL", "")
    monkeypatch.setattr(config, "EMULATOR_SERIAL", "")
    monkeypatch.setattr(config, "PINNED_SERIAL", "")
    monkeypatch.delenv("ANDROID_SERIAL", raising=False)
    monkeypatch.delenv("EMULATOR_SERIAL", raising=False)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path / "artifacts")
    monkeypatch.setattr(dev, "cached_activity", lambda: "")
    monkeypatch.setattr(dev, "device_type", lambda serial: "emulator")
    # The first call initializes the session, which resolves the device
    # through get_device(): the real path that takes the lease.
    monkeypatch.setattr(server, "_session_initialized", False)
    yield
    dev.release_lease(SERIAL, unconditionally=True)


class _Info(SimpleNamespace):
    def __init__(self, serial, state="device"):
        super().__init__(serial=serial, state=state, tags={})


class _Client:
    def __init__(self, serials=()):
        self.infos = [_Info(s) for s in serials]

    def list(self, extended=False):
        return self.infos

    def device_list(self):
        return [SimpleNamespace(serial=i.serial, get_state=lambda: "device") for i in self.infos]


def _fake_get_device(monkeypatch):
    """get_device() that takes the lease for SERIAL, like the real one does."""
    def fake(serial=None):
        lease = dev.acquire_lease(SERIAL, wait=False)
        assert lease["acquired"], lease
        return _FakeDevice()
    monkeypatch.setattr(dev, "get_device", fake)


@pytest.fixture
def flow_file(tmp_path):
    p = tmp_path / "lease57.yaml"
    p.write_text(FLOW_YAML)
    return p


def _lease_is_ours():
    return dev.lease_status(SERIAL)["is_ours"]


def _call(name, args):
    return asyncio.run(server.call_tool(name, args))


def _text(out):
    content = getattr(out, "content", out)
    return content[0].text


class _FakeFlowResult:
    def to_dict(self):
        return {"status": "passed", "ok": True}


def _fake_flow_run(monkeypatch):
    """A flow run that touches the device through the lease code, then passes."""
    from android_automation import flows

    def fake_run(flow, **kw):
        dev.get_device()  # the run's own device use (already leased: heartbeat or acquire)
        return _FakeFlowResult()

    monkeypatch.setattr(flows, "run_flow", fake_run)


# ---- (a) and (b): dispatcher lease scope -----------------------------------

def test_run_flow_over_mcp_releases_the_lease_taken_by_dispatcher(monkeypatch, flow_file):
    _fake_get_device(monkeypatch)
    _fake_flow_run(monkeypatch)
    assert not dev.lease_status(SERIAL)["leased"]

    _call("run_flow", {"path_or_name": str(flow_file)})

    assert not _lease_is_ours()
    assert not dev.lease_status(SERIAL)["leased"]


def test_run_flow_with_recovery_over_mcp_releases_the_lease(monkeypatch, flow_file):
    _fake_get_device(monkeypatch)
    _fake_flow_run(monkeypatch)

    _call("run_flow_with_recovery", {"path_or_name": str(flow_file)})

    assert not dev.lease_status(SERIAL)["leased"]


def test_run_flow_over_mcp_keeps_a_lease_held_before_the_call(monkeypatch, flow_file):
    _fake_get_device(monkeypatch)
    _fake_flow_run(monkeypatch)
    assert dev.acquire_lease(SERIAL, wait=False)["acquired"]

    _call("run_flow", {"path_or_name": str(flow_file)})

    assert _lease_is_ours()


# ---- (c): unlock_emulator auto-detect ---------------------------------------

def test_unlock_emulator_without_serial_unlocks_the_auto_detected_device(monkeypatch):
    monkeypatch.setattr(dev, "get_client", lambda: _Client([SERIAL]))
    assert dev.acquire_lease(SERIAL, wait=False)["acquired"]
    assert _lease_is_ours()

    out = _call("unlock_emulator", {})

    assert not dev.lease_status(SERIAL)["leased"]
    assert "No device serial set" not in _text(out)


def test_unlock_emulator_without_serial_reports_resolution_error(monkeypatch):
    monkeypatch.setattr(dev, "get_client", lambda: _Client([]))

    out = _call("unlock_emulator", {})

    assert "No online Android devices found" in _text(out)


# ---- (d): capabilities ------------------------------------------------------

def _capabilities(monkeypatch):
    monkeypatch.setattr(dev, "get_client", lambda: _Client([]))
    return json.loads(_text(_call("get_capabilities", {})))


def test_capabilities_features_have_no_tests(monkeypatch):
    assert "tests" not in _capabilities(monkeypatch)["features"]


def test_capabilities_tool_counts_match_the_real_profiles(monkeypatch):
    caps = _capabilities(monkeypatch)
    full = server.profile_tool_names("full")
    lean = server.profile_tool_names("lean")
    assert len(full) == 42 and len(lean) == 27
    assert caps["tool_profiles"] == {
        "full": f"All tools ({len(full)})",
        "lean": f"UI loop essentials ({len(lean)})",
    }


def test_capabilities_routing_reflects_auto_detect(monkeypatch):
    routing = _capabilities(monkeypatch)["routing"]
    assert routing["serial_required_without_session"] is False
    assert routing["auto_detect"] == "single online device when no serial/session/default"
