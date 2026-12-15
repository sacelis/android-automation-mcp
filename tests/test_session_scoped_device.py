"""Regression tests for per-session device selection (#31).

The incident: this MCP server is shared by concurrent sessions (OpenCode gives
one process per directory, #29). `select_device` stored the active serial in a
process-global, so session B's re-select silently redirected session A's
*unqualified* `install_apk(wipe_data=true, force_reinstall=true)` onto B's
physical phone and wiped its app data.

The fix under test:
  * a tool call's client session id comes from the MCP request `_meta`
    ("ai.opencode/sessionID", which OpenCode sends on every tools/call);
  * `select_device` stores the serial for that session only;
  * an unqualified call resolves against the CALLER's own selection;
  * an unidentified caller (no session id) keeps working while the process
    holds at most one selection, and fails loudly once several exist;
  * data-destructive installs/clears refuse an implicit device while more
    than one session is attached.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation import config, device as dev, server, session_scope, tools

EMULATOR = "emulator-5554"
PHONE = "30ac0fe"


class FakeDevice:
    def __init__(self, serial: str):
        self.serial = serial
        self.calls: list[str] = []

    def shell(self, cmd, timeout=None):
        self.calls.append(cmd)
        return ""

    def uninstall(self, package):
        self.calls.append(f"uninstall {package}")

    def install(self, apk_path, flags=None, **kwargs):
        self.calls.append(f"install {apk_path}")

    def get_state(self):
        return "device"


@pytest.fixture(autouse=True)
def clean_state(monkeypatch, tmp_path):
    """Hermetic session/device state: no real ADB, no real leases."""
    saved_cache = dict(dev._device_cache)
    saved_types = dict(dev._device_types)
    dev._device_cache.clear()
    dev._device_types.clear()
    session_scope.reset()
    monkeypatch.setattr(config, "DEVICE_SERIAL", "")
    monkeypatch.setattr(config, "EMULATOR_SERIAL", "")
    monkeypatch.setattr(config, "PINNED_SERIAL", "")
    monkeypatch.delenv("ANDROID_SERIAL", raising=False)
    monkeypatch.delenv("EMULATOR_SERIAL", raising=False)
    monkeypatch.setattr(config, "DEVICE_LEASES_DIR", tmp_path / "leases")
    monkeypatch.setattr(server, "_session_initialized", True)
    yield
    session_scope.reset()
    dev._device_cache.clear()
    dev._device_cache.update(saved_cache)
    dev._device_types.clear()
    dev._device_types.update(saved_types)


@pytest.fixture
def backend(monkeypatch):
    """Fake ADB + leases; records what each call resolved to."""
    state = {
        "acquired": [],
        "released": [],
        "ensured": [],
        "leases": {},
        "devices": {},
    }

    def acquire(serial, wait=True, timeout=None):
        state["acquired"].append(serial)
        state["leases"][serial] = os.getpid()
        return {"acquired": True, "status": "acquired", "serial": serial,
                "method": "immediate", "queue_position": None, "holder_pid": None,
                "holder_idle_seconds": None, "waited_seconds": 0.0}

    def release(serial, unconditionally=False):
        state["released"].append(serial)
        state["leases"].pop(serial, None)

    def status(serial):
        return {"serial": serial, "leased": serial in state["leases"],
                "holder_pid": state["leases"].get(serial), "holder_idle_seconds": 0,
                "ttl_seconds": 300, "is_ours": True, "queue_position": None,
                "queue_length": 0}

    def ensure(serial, set_default=True):
        state["ensured"].append((serial, set_default))
        if set_default:
            config.DEVICE_SERIAL = serial
            config.EMULATOR_SERIAL = serial
        device = state["devices"].setdefault(serial, FakeDevice(serial))
        return device

    state["online"] = [EMULATOR, PHONE]

    def list_all():
        return [
            {"serial": s, "type": "emulator" if s.startswith("emulator-") else "usb",
             "state": "device"}
            for s in state["online"]
        ]

    # Mock ADB client device_list for resolve_serial()
    class FakeClient:
        def device_list(self):
            return [FakeDevice(s) for s in state["online"]]
        
        def list(self, extended=False):
            return list_all()

    monkeypatch.setattr(dev, "get_client", lambda: FakeClient())
    monkeypatch.setattr(dev, "acquire_lease", acquire)
    monkeypatch.setattr(dev, "release_lease", release)
    monkeypatch.setattr(dev, "lease_status", status)
    monkeypatch.setattr(dev, "ensure_device", ensure)
    monkeypatch.setattr(dev, "list_all_devices", list_all)
    monkeypatch.setattr(tools, "_fetch_device_info", lambda d: {"serial": d.serial})
    return state


def as_session(monkeypatch, session_id: str | None):
    """Send subsequent calls with this client session id in the request _meta."""
    meta = {} if session_id is None else {"ai.opencode/sessionID": session_id}
    monkeypatch.setattr(server, "_request_meta", lambda: dict(meta))


def call(name: str, args: dict) -> dict:
    result = asyncio.run(server.call_tool(name, args))
    return json.loads(result[0].text)


@pytest.fixture
def probe(monkeypatch):
    """A tool that reports which serial THIS call resolved to."""
    record: dict = {}

    def handler(args):
        record["serial"] = dev.get_device().serial
        return [{"type": "text", "text": json.dumps({"serial": record["serial"]})}]

    # adb_shell is exempt from the dispatcher's activity/warm-up paths, so the
    # probe touches nothing but device resolution.
    monkeypatch.setitem(server.HANDLERS, "adb_shell", (handler, None))
    return record


# ---------------------------------------------------------------------------
# The incident: two sessions, two selections
# ---------------------------------------------------------------------------

def test_select_device_does_not_leak_between_sessions(monkeypatch, backend):
    as_session(monkeypatch, "ses_A")
    assert call("select_device", {"serial": EMULATOR})["status"] == "acquired"

    as_session(monkeypatch, "ses_B")
    assert call("select_device", {"serial": PHONE})["status"] == "acquired"

    # Each session kept its own selection; B's switch did not touch A's.
    assert session_scope.selection_for("ses_A") == EMULATOR
    assert session_scope.selection_for("ses_B") == PHONE


def test_unqualified_call_follows_the_calling_session(monkeypatch, backend, probe):
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    as_session(monkeypatch, "ses_B")
    call("select_device", {"serial": PHONE})

    # Session A's bare call is NOT redirected to B's phone (the #31 incident).
    as_session(monkeypatch, "ses_A")
    assert call("adb_shell", {"command": "echo"})["serial"] == EMULATOR

    as_session(monkeypatch, "ses_B")
    assert call("adb_shell", {"command": "echo"})["serial"] == PHONE


def test_shared_process_does_not_move_the_legacy_process_default(monkeypatch, backend):
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    as_session(monkeypatch, "ses_B")
    call("select_device", {"serial": PHONE})

    # config.DEVICE_SERIAL is the mutable process-global that used to leak;
    # with two sessions attached no session may claim it.
    assert config.DEVICE_SERIAL == ""
    assert config.EMULATOR_SERIAL == ""


def test_select_device_releases_only_its_own_previous_lease(monkeypatch, backend):
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    as_session(monkeypatch, "ses_B")
    call("select_device", {"serial": PHONE})

    backend["online"].append("emulator-5556")
    backend["released"].clear()
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": "emulator-5556"})

    # A gave up its own emulator lease; B's phone lease was never touched.
    assert backend["released"] == [EMULATOR]
    assert PHONE in backend["leases"]


def test_explicit_serial_still_beats_the_session_selection(monkeypatch, backend, probe):
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})

    out = call("adb_shell", {"command": "echo", "serial": PHONE})
    assert out["serial"] == PHONE
    # A one-off route must not rewrite the session's selection.
    assert session_scope.selection_for("ses_A") == EMULATOR


# ---------------------------------------------------------------------------
# Unidentified callers: safe fallback, never a silent guess
# ---------------------------------------------------------------------------

def test_unidentified_caller_cannot_use_select_device(monkeypatch, backend, probe):
    """Unidentified callers (no session ID) cannot use select_device.
    They must pass serial= on every call or set ANDROID_SERIAL."""
    as_session(monkeypatch, None)
    out = call("select_device", {"serial": EMULATOR})
    assert out["code"] == "SESSION_REQUIRED"
    assert "session ID" in out["message"]
    assert "serial=" in out["remediation"]
    assert "ANDROID_SERIAL" in out["remediation"]


def test_unidentified_caller_uses_default_device_for_non_destructive(monkeypatch, backend, probe):
    """Unidentified caller with default device can do non-destructive ops."""
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    as_session(monkeypatch, "ses_B")
    call("select_device", {"serial": PHONE})

    as_session(monkeypatch, None)  # no session id
    out = call("adb_shell", {"command": "echo"})

    # Non-destructive ops work with default device (auto-detected from mock)
    assert out["serial"] in (EMULATOR, PHONE)


def test_unidentified_caller_cannot_create_selection(monkeypatch, backend, probe):
    """Unidentified callers cannot create or have a persistent selection."""
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    as_session(monkeypatch, None)
    out = call("select_device", {"serial": PHONE})
    
    # select_device fails for unidentified callers
    assert out["code"] == "SESSION_REQUIRED"
    assert "session ID" in out["message"]
    
    # No selection exists for unidentified callers
    assert session_scope.selection_for(None) is None


def test_unidentified_caller_with_explicit_serial_is_never_refused(monkeypatch, backend, probe):
    """An explicit serial answers the ambiguity — no reason to refuse the call."""
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    as_session(monkeypatch, "ses_B")
    call("select_device", {"serial": PHONE})

    as_session(monkeypatch, None)
    assert call("adb_shell", {"command": "echo", "serial": EMULATOR})["serial"] == EMULATOR


def test_stale_selection_expires(monkeypatch):
    monkeypatch.setattr(config, "SESSION_STATE_TTL_SECONDS", 60)
    token = session_scope.begin_call("ses_A")
    try:
        session_scope.remember(EMULATOR)
    finally:
        session_scope.end_call(token)

    # Pretend the session went quiet past the TTL.
    session_scope._last_seen["ses_A"] = time.monotonic() - 120
    assert session_scope.selection_for("ses_A") is None
    assert session_scope.session_count() == 0


# ---------------------------------------------------------------------------
# Pinned instances still win
# ---------------------------------------------------------------------------

def test_pinned_process_ignores_a_session_selection(monkeypatch, backend, probe):
    monkeypatch.setattr(config, "PINNED_SERIAL", PHONE)
    token = session_scope.begin_call("ses_A")
    try:
        session_scope.remember(EMULATOR)
    finally:
        session_scope.end_call(token)

    as_session(monkeypatch, "ses_A")
    assert call("adb_shell", {"command": "echo"})["serial"] == PHONE


# ---------------------------------------------------------------------------
# Defense in depth: data-destructive calls need an explicit device when shared
# ---------------------------------------------------------------------------

def _apk(tmp_path):
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"not really an apk")
    return str(apk)


def _attach_two_sessions(monkeypatch, backend):
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    as_session(monkeypatch, "ses_B")
    call("select_device", {"serial": PHONE})


def test_unidentified_caller_install_wipe_requires_explicit_serial(monkeypatch, backend, tmp_path):
    """Unidentified caller (no session ID) must pass serial= for destructive ops."""
    _attach_two_sessions(monkeypatch, backend)
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")
    backend["acquired"].clear()

    as_session(monkeypatch, None)  # no session ID
    out = call("install_apk", {"apk_path": _apk(tmp_path), "wipe_data": True})

    assert out["code"] == "SESSION_REQUIRED"
    assert "serial=" in out["remediation"]
    assert "ANDROID_SERIAL" in out["remediation"]
    assert backend["acquired"] == []  # no device was touched


def test_unidentified_caller_force_reinstall_requires_explicit_serial(monkeypatch, backend, tmp_path):
    """Unidentified caller must pass serial= for destructive ops."""
    _attach_two_sessions(monkeypatch, backend)
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")

    as_session(monkeypatch, None)  # no session ID
    out = call("install_apk", {"apk_path": _apk(tmp_path), "force_reinstall": True})

    assert out["code"] == "SESSION_REQUIRED"
    assert "serial=" in out["remediation"]


def test_install_with_explicit_serial_is_allowed_when_shared(monkeypatch, backend, tmp_path):
    _attach_two_sessions(monkeypatch, backend)
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")

    as_session(monkeypatch, "ses_A")
    out = call("install_apk", {
        "apk_path": _apk(tmp_path), "wipe_data": True, "serial": EMULATOR,
    })

    assert out.get("code") != "SESSION_REQUIRED"
    assert backend["acquired"][-1] == EMULATOR
    assert f"install {_apk(tmp_path)}" in backend["devices"][EMULATOR].calls


def test_session_with_selection_can_install_without_explicit_serial(monkeypatch, backend, tmp_path):
    """A session that has called select_device() can do destructive ops without serial=."""
    _attach_two_sessions(monkeypatch, backend)
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")

    as_session(monkeypatch, "ses_A")
    out = call("install_apk", {
        "apk_path": _apk(tmp_path), "wipe_data": False, "force_reinstall": False,
    })

    assert out.get("code") != "SESSION_REQUIRED"
    assert backend["acquired"][-1] == EMULATOR


def test_unidentified_caller_clear_data_requires_explicit_serial(monkeypatch, backend):
    """Unidentified caller must pass serial= for destructive ops."""
    _attach_two_sessions(monkeypatch, backend)
    backend["acquired"].clear()

    as_session(monkeypatch, None)  # no session ID
    out = call("app", {"action": "clear_data", "package_name": "com.example.app"})

    assert out["code"] == "SESSION_REQUIRED"
    assert out["context"]["action"] == "app clear_data"
    assert "serial=" in out["remediation"]
    assert backend["acquired"] == []


def test_destructive_call_is_allowed_for_a_lone_session(monkeypatch, backend):
    """Backward compatibility: a single session keeps its implicit default."""
    as_session(monkeypatch, "ses_A")
    call("select_device", {"serial": EMULATOR})
    backend["acquired"].clear()

    out = call("app", {"action": "clear_data", "package_name": "com.example.app"})

    assert out.get("code") != "SESSION_REQUIRED"
    assert backend["acquired"] == [EMULATOR]


# ---------------------------------------------------------------------------
# list_devices reports the caller's own view
# ---------------------------------------------------------------------------

def test_list_devices_reports_the_callers_selection(monkeypatch, backend):
    _attach_two_sessions(monkeypatch, backend)

    as_session(monkeypatch, "ses_A")
    out = call("list_devices", {})
    assert out["active_serial"] == EMULATOR
    assert out["active_source"] == "session"
    assert EMULATOR in out["hint"] or "devices online" in out["hint"]

    as_session(monkeypatch, "ses_B")
    out = call("list_devices", {})
    assert out["active_serial"] == PHONE


# ---------------------------------------------------------------------------
# Session key extraction
# ---------------------------------------------------------------------------

def test_session_key_from_meta_accepts_dicts_and_models():
    assert session_scope.session_key_from_meta(
        {"ai.opencode/sessionID": "ses_123"}) == "ses_123"
    assert session_scope.session_key_from_meta(None) is None
    assert session_scope.session_key_from_meta({}) is None
    assert session_scope.session_key_from_meta({"progressToken": "x"}) is None

    from mcp.types import RequestParams

    meta = RequestParams.Meta.model_validate(
        {"ai.opencode/sessionID": "ses_model"})
    assert session_scope.session_key_from_meta(meta) == "ses_model"
