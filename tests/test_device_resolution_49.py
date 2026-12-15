"""#49: no implicit emulator cold-start, single-device auto-detect, real version."""

from __future__ import annotations

import time as real_time
from types import SimpleNamespace

import pytest

from android_automation import config, device as dev, session_scope, tools
from android_automation.device_errors import DeviceUnreachable
from android_automation.flows import engine
from android_automation.flows.models import FlowDef


class _Info(SimpleNamespace):
    def __init__(self, serial, state="device"):
        super().__init__(serial=serial, state=state, tags={})


class _Client:
    def __init__(self, serials=(), states=None):
        self.infos = [_Info(s, (states or {}).get(s, "device")) for s in serials]

    def list(self, extended=False):
        return self.infos

    def device_list(self):
        return [SimpleNamespace(serial=i.serial, get_state=lambda i=i: i.state)
                for i in self.infos if i.state == "device"]


class _FakeClock:
    """Virtual time for the device module only: sleep advances `now`, nothing waits."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def __getattr__(self, name):
        return getattr(real_time, name)


@pytest.fixture
def clock(monkeypatch):
    fake = _FakeClock()
    monkeypatch.setattr(dev, "time", fake)
    return fake


@pytest.fixture(autouse=True)
def clean(monkeypatch, clock):
    monkeypatch.setattr(config, "DEVICE_SERIAL", "")
    monkeypatch.setattr(config, "EMULATOR_SERIAL", "")
    monkeypatch.setattr(config, "PINNED_SERIAL", "")
    monkeypatch.delenv("EMULATOR_SERIAL", raising=False)
    dev.reset_device_cache()

    def boom(*a, **k):
        raise AssertionError("emulator must not be cold-started implicitly")
    monkeypatch.setattr(dev, "api_start", boom)


def _client(monkeypatch, *serials, states=None):
    c = _Client(serials, states)
    monkeypatch.setattr(dev, "get_client", lambda: c)
    return c


def test_vanished_emulator_fails_fast_without_cold_start(monkeypatch):
    _client(monkeypatch)  # emulator gone from ADB
    with pytest.raises(DeviceUnreachable) as ei:
        dev.ensure_device("emulator-5554")
    assert "start_emulator" in str(ei.value)


def test_vanished_usb_device_is_device_unreachable(monkeypatch):
    _client(monkeypatch)
    with pytest.raises(DeviceUnreachable):
        dev.ensure_device("R5CT123")


def test_flow_step_on_vanished_device_errors_in_seconds(monkeypatch, tmp_path, clock):
    _client(monkeypatch)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    monkeypatch.setattr(config, "DEVICE_SERIAL", "emulator-5554")
    monkeypatch.setattr(dev, "acquire_lease", lambda *a, **k: {"acquired": True})
    monkeypatch.setattr(dev, "release_lease", lambda *a, **k: None)
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Customers"}, "self_heal": False}],
                   on_error=[{"tap": {"label": "Recover"}}])
    r = engine.run_flow(flow)
    assert clock.now < 10  # virtual seconds: the grace window, not a hang
    assert r.status == "error"
    assert r.failure["kind"] == "device_unreachable"
    assert r.to_dict()["on_error"] == {"ran": False, "skipped_reason": "device_unreachable"}


@pytest.mark.parametrize("env_value", [None, ""])
def test_single_online_device_used_without_serial(monkeypatch, env_value):
    if env_value is None:
        monkeypatch.delenv("ANDROID_SERIAL", raising=False)
    else:
        monkeypatch.setenv("ANDROID_SERIAL", env_value)
    _client(monkeypatch, "emulator-5554")
    assert dev.resolve_target_serial() == "emulator-5554"


def test_unauthorized_extra_device_does_not_block_auto_detect(monkeypatch):
    _client(monkeypatch, "emulator-5554", "R5CT123", states={"R5CT123": "unauthorized"})
    assert dev.resolve_target_serial() == "emulator-5554"


def test_zero_devices_error_is_clear(monkeypatch):
    _client(monkeypatch)
    with pytest.raises(RuntimeError, match="No online Android devices"):
        dev.resolve_target_serial()


def test_multiple_devices_error_lists_them(monkeypatch):
    _client(monkeypatch, "emulator-5554", "R5CT123")
    with pytest.raises(RuntimeError) as ei:
        dev.resolve_target_serial()
    msg = str(ei.value)
    assert "2 online devices" in msg and "emulator-5554" in msg and "R5CT123" in msg


def test_explicit_serial_still_wins(monkeypatch):
    _client(monkeypatch, "emulator-5554", "R5CT123")
    assert dev.resolve_target_serial("R5CT123") == "R5CT123"


def test_session_selection_unchanged(monkeypatch):
    _client(monkeypatch, "emulator-5554", "R5CT123")
    tok = session_scope.begin_call("sess-1")
    try:
        session_scope.remember("R5CT123")
        assert dev.resolve_target_serial() == "R5CT123"
    finally:
        session_scope.end_call(tok)


def test_capabilities_lists_devices_and_real_version(monkeypatch):
    import json
    _client(monkeypatch, "emulator-5554")
    out = json.loads(tools.handle_get_capabilities({})[0].text)
    assert [d["serial"] for d in out["devices"]] == ["emulator-5554"]
    assert out["version"] == tools.server_version()


def test_server_version_matches_pyproject():
    import ast
    import tomllib
    from pathlib import Path

    import android_automation

    root = Path(__file__).resolve().parent.parent
    cfg = tomllib.loads((root / "pyproject.toml").read_text())
    assert "version" in cfg["project"]["dynamic"]
    attr = cfg["tool"]["setuptools"]["dynamic"]["version"]["attr"]
    assert attr == "android_automation.__version__"
    tree = ast.parse((root / "android_automation" / "__init__.py").read_text())
    literal = next(n.value.value for n in tree.body
                   if isinstance(n, ast.Assign)
                   and any(getattr(t, "id", "") == "__version__" for t in n.targets))
    assert tools.server_version() == android_automation.__version__ == literal


class _Returning(_Client):
    """A device that is absent until fake-clock `back_at`, then listed again."""

    def __init__(self, serial, clock, back_at):
        super().__init__([])
        self._serial, self._clock, self._back_at = serial, clock, back_at

    def device_list(self):
        if self._clock.now < self._back_at:
            return []
        return [SimpleNamespace(serial=self._serial, get_state=lambda: "device")]


def test_device_reappearing_within_grace_succeeds(monkeypatch, clock):
    monkeypatch.setattr(dev, "get_client", lambda: _Returning("R5CT123", clock, back_at=2))
    d = dev.ensure_device("R5CT123")
    assert d.serial == "R5CT123"
    assert 2 <= clock.now < dev.RECONNECT_GRACE_SECONDS


def test_device_gone_past_deadline_is_unreachable(monkeypatch, clock):
    monkeypatch.setattr(dev, "get_client", lambda: _Returning("R5CT123", clock, back_at=10**9))
    with pytest.raises(DeviceUnreachable):
        dev.ensure_device("R5CT123")
    assert clock.now >= 5


def test_auto_detected_serial_is_not_persisted(monkeypatch, clock):
    client = _client(monkeypatch, "R5CT123")
    monkeypatch.setattr(dev, "acquire_lease", lambda *a, **k: {"acquired": True})
    monkeypatch.setattr(dev, "release_lease", lambda *a, **k: None)

    dev.get_device()
    assert config.DEVICE_SERIAL == "" and config.EMULATOR_SERIAL == ""

    client.infos.append(_Info("emulator-5554"))
    with pytest.raises(RuntimeError, match="2 online devices"):
        dev.get_device()
