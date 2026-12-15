"""Local SDK emulator backend (#63). Every subprocess and adb call is faked.

Nothing here starts, stops or talks to a real emulator or device: `_run`,
`_spawn`, `find_emulator_binary` and the clock are replaced for each test.
"""

import json
import stat
import subprocess
from types import SimpleNamespace

import pytest

from android_automation import config, device as dev, emulator_local as emu
from android_automation import tools

FAKE_BIN = "/fake-sdk/emulator/emulator"


class FakeClock:
    """Replaces emulator_local.time: sleep() advances monotonic time."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeSDK:
    """Routes the `emulator` and `adb` argv lists emulator_local builds."""

    def __init__(self, avds=("Pixel_7", "Pixel_8"), boots=True, new_serial="emulator-5554"):
        self.avds = list(avds)
        self.boots = boots
        self.new_serial = new_serial
        self.spawned = False
        self.calls = []
        self.kill_rc = 0

    def run(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[-1] == "-list-avds":
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.avds) + "\n", "")
        if argv[1:2] == ["devices"]:
            lines = ["List of devices attached"]
            if self.spawned and self.new_serial:
                lines.append(f"{self.new_serial}\tdevice")
            return subprocess.CompletedProcess(argv, 0, "\n".join(lines) + "\n", "")
        if "getprop" in argv:
            out = "1" if self.boots else "0"
            return subprocess.CompletedProcess(argv, 0, out + "\n", "")
        if "emu" in argv and "kill" in argv:
            return subprocess.CompletedProcess(argv, self.kill_rc, "", "KO: no" if self.kill_rc else "")
        raise AssertionError(f"unexpected command {argv}")

    def spawn(self, argv, log_path):
        self.calls.append(["SPAWN", *argv])
        self.spawned = True
        return SimpleNamespace(poll=lambda: None, returncode=None)


@pytest.fixture
def sdk(monkeypatch, tmp_path):
    """A fake SDK: binary present, adb/emulator faked, clock controlled."""
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.setattr(config, "SCREENSHOT_DIR", tmp_path / "shots")
    monkeypatch.setattr(config, "BOOT_TIMEOUT", 30)
    monkeypatch.setattr(config, "EMULATOR_AVD", "")
    monkeypatch.setattr(config, "EMULATOR_EXTRA_ARGS", "")
    monkeypatch.setattr(config, "EMULATOR_API_URL", "")
    monkeypatch.setattr(emu, "find_emulator_binary", lambda: FAKE_BIN)
    clock = FakeClock()
    monkeypatch.setattr(emu, "time", clock)
    fake = FakeSDK()
    monkeypatch.setattr(emu, "_run", fake.run)
    monkeypatch.setattr(emu, "_spawn", fake.spawn)
    fake.clock = clock
    return fake


def _make_binary(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


# ── binary lookup order ─────────────────────────────────────────────────


def test_binary_prefers_android_sdk_root(monkeypatch, tmp_path):
    root = _make_binary(tmp_path / "root" / "emulator" / "emulator")
    _make_binary(tmp_path / "home" / "emulator" / "emulator")
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path / "root"))
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "home"))
    assert emu.find_emulator_binary() == root


def test_binary_falls_back_to_android_home(monkeypatch, tmp_path):
    home = _make_binary(tmp_path / "home" / "emulator" / "emulator")
    monkeypatch.setenv("ANDROID_SDK_ROOT", str(tmp_path / "missing"))
    monkeypatch.setenv("ANDROID_HOME", str(tmp_path / "home"))
    assert emu.find_emulator_binary() == home


def test_binary_falls_back_to_path(monkeypatch, tmp_path):
    on_path = _make_binary(tmp_path / "bin" / "emulator")
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    assert emu.find_emulator_binary() == on_path


def test_binary_none_when_nowhere(monkeypatch, tmp_path):
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert emu.find_emulator_binary() is None


# ── no binary ───────────────────────────────────────────────────────────


def test_no_binary_error_names_sdk_root(monkeypatch, sdk):
    monkeypatch.setattr(emu, "find_emulator_binary", lambda: None)
    with pytest.raises(emu.EmulatorError, match="ANDROID_SDK_ROOT"):
        emu.start("Pixel_7")
    assert not any("-avd" in c for c in sdk.calls)


def test_start_tool_reports_missing_binary(monkeypatch, sdk):
    monkeypatch.setattr(emu, "find_emulator_binary", lambda: None)
    text = tools.handle_start_emulator({"avd": "Pixel_7"})[0].text
    assert "Failed to start emulator" in text and "ANDROID_SDK_ROOT" in text


# ── unknown AVD ─────────────────────────────────────────────────────────


def test_unknown_avd_lists_available(sdk):
    with pytest.raises(emu.EmulatorError) as ei:
        emu.start("Nope")
    msg = str(ei.value)
    assert "Unknown AVD 'Nope'" in msg
    assert "Pixel_7, Pixel_8" in msg
    assert not any(c[0] == "SPAWN" for c in sdk.calls)


def test_choose_avd_uses_only_avd(sdk):
    sdk.avds = ["Solo"]
    assert emu.choose_avd("") == "Solo"


def test_choose_avd_uses_configured_default(monkeypatch, sdk):
    monkeypatch.setattr(config, "EMULATOR_AVD", "Pixel_8")
    assert emu.choose_avd("") == "Pixel_8"


def test_choose_avd_requires_choice_when_several(sdk):
    with pytest.raises(emu.EmulatorError, match="avd=<name>"):
        emu.choose_avd("")


def test_choose_avd_none_defined(sdk):
    sdk.avds = []
    with pytest.raises(emu.EmulatorError, match="No AVDs"):
        emu.choose_avd("")


# ── successful start ────────────────────────────────────────────────────


def test_start_returns_serial_and_elapsed(sdk):
    info = emu.start("Pixel_7")
    assert info["serial"] == "emulator-5554"
    assert info["avd"] == "Pixel_7"
    assert info["boot_seconds"] >= 0
    spawn = next(c for c in sdk.calls if c[0] == "SPAWN")
    assert spawn[1:] == [FAKE_BIN, "-avd", "Pixel_7"]


def test_start_passes_extra_args_from_config(monkeypatch, sdk):
    monkeypatch.setattr(config, "EMULATOR_EXTRA_ARGS", "-no-snapshot -gpu swiftshader_indirect")
    emu.start("Pixel_7")
    spawn = next(c for c in sdk.calls if c[0] == "SPAWN")
    assert spawn[1:] == [FAKE_BIN, "-avd", "Pixel_7", "-no-snapshot", "-gpu", "swiftshader_indirect"]


def test_spawn_is_detached_with_log_file(monkeypatch, tmp_path):
    seen = {}

    class FakePopen:
        def __init__(self, argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs

    monkeypatch.setattr(emu.subprocess, "Popen", FakePopen)
    log = tmp_path / "logs" / "emulator-Pixel_7.log"
    emu._spawn(["emu-bin", "-avd", "Pixel_7"], log)
    assert seen["kwargs"]["start_new_session"] is True
    assert seen["kwargs"]["stdin"] == subprocess.DEVNULL
    assert seen["kwargs"]["stderr"] == subprocess.STDOUT
    assert log.exists()


def test_start_tool_returns_serial(monkeypatch, sdk):
    monkeypatch.setattr(config, "EMULATOR_SERIAL", "")
    body = json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)
    assert body["status"] == "booted"
    assert body["serial"] == "emulator-5554"
    assert config.EMULATOR_SERIAL == "emulator-5554"


# ── boot timeout ────────────────────────────────────────────────────────


def test_boot_timeout_returns_booting(sdk):
    sdk.boots = False  # the new serial never reports sys.boot_completed=1
    info = emu.start("Pixel_7", timeout=10)
    assert info["status"] == "booting"
    assert info["serial"] == "emulator-5554"
    assert "list_devices" in info["message"]


def test_boot_timeout_when_no_new_serial_appears(sdk):
    sdk.new_serial = None
    info = emu.start("Pixel_7", timeout=5)
    assert info["status"] == "booting" and info["serial"] is None


def test_early_emulator_exit_is_reported(monkeypatch, sdk):
    monkeypatch.setattr(emu, "_spawn", lambda argv, log: SimpleNamespace(poll=lambda: 1, returncode=1))
    with pytest.raises(emu.EmulatorError, match="exited with code 1"):
        emu.start("Pixel_7", timeout=5)


# ── stop ────────────────────────────────────────────────────────────────


def test_stop_runs_emu_kill(sdk):
    result = emu.stop("emulator-5554")
    assert result == {"status": "stopped", "serial": "emulator-5554"}
    assert sdk.calls[-1][-4:] == ["-s", "emulator-5554", "emu", "kill"]


def test_stop_failure_is_reported(sdk):
    sdk.kill_rc = 1
    with pytest.raises(emu.EmulatorError, match="Could not stop emulator-5554"):
        emu.stop("emulator-5554")


def test_stop_requires_serial(sdk):
    with pytest.raises(emu.EmulatorError, match="No emulator serial"):
        emu.stop("")
    assert sdk.calls == []


def test_stop_tool_uses_local_backend(monkeypatch, sdk):
    monkeypatch.setattr(dev, "reset_device_cache", lambda *a, **k: None)
    monkeypatch.setattr(dev, "release_lease", lambda *a, **k: None)
    body = json.loads(tools.handle_stop_emulator({"serial": "emulator-5554"})[0].text)
    assert body == {"status": "stopped", "serial": "emulator-5554"}
    assert sdk.calls[-1][-4:] == ["-s", "emulator-5554", "emu", "kill"]


# ── HTTP backend only when EMULATOR_API_URL is set ──────────────────────


def test_http_not_used_when_url_empty(monkeypatch, sdk):
    def boom(*a, **k):
        raise AssertionError("HTTP service must not be called without EMULATOR_API_URL")
    monkeypatch.setattr(dev, "api_start", boom)
    monkeypatch.setattr(dev, "api_stop", boom)
    monkeypatch.setattr(dev, "api_list", boom)
    tools.handle_start_emulator({"avd": "Pixel_7"})
    assert any(c[0] == "SPAWN" for c in sdk.calls)


def test_http_used_when_url_set(monkeypatch, sdk):
    monkeypatch.setattr(config, "EMULATOR_API_URL", "http://127.0.0.1:9999")
    seen = {}

    def fake_api_start(session, timeout=None):
        seen["session"] = session
        return {"serial": "emulator-5560", "port": 5560, "pid": 7}

    monkeypatch.setattr(dev, "api_start", fake_api_start)
    monkeypatch.setattr(dev, "get_client", lambda: object())
    monkeypatch.setattr(dev, "wait_for_device", lambda client, serial, timeout=120: None)
    body = json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)
    assert seen["session"] == config.EMULATOR_SESSION
    assert body["serial"] == "emulator-5560"
    assert not any(c[0] == "SPAWN" for c in sdk.calls)


def test_default_api_url_is_empty(monkeypatch):
    monkeypatch.delenv("EMULATOR_API_URL", raising=False)
    assert config._compute_config()["EMULATOR_API_URL"] == ""


# ── list action ─────────────────────────────────────────────────────────


def test_list_action_returns_avds(sdk):
    text = tools.handle_emulator({"action": "list"})[0].text
    assert '"Pixel_7"' in text and '"Pixel_8"' in text


# ── start never blocks past the deadline (#2) ───────────────────────────


def test_start_deadline_caps_boot_timeout(monkeypatch, sdk):
    monkeypatch.setattr(config, "BOOT_TIMEOUT", 600)
    monkeypatch.setattr(config, "START_DEADLINE", 20)
    sdk.boots = False
    info = emu.start("Pixel_7")
    assert info["status"] == "booting"
    assert sdk.clock.now - 1000.0 <= 24  # 20s deadline plus one poll step


def test_start_tool_never_booting_returns_booting(monkeypatch, sdk):
    monkeypatch.setattr(config, "START_DEADLINE", 10)
    sdk.boots = False
    body = json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)
    assert body["status"] == "booting"


def test_start_tool_failure_is_structured(monkeypatch, sdk):
    monkeypatch.setattr(emu, "find_emulator_binary", lambda: None)
    body = json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)
    assert body["status"] == "failed" and "ANDROID_SDK_ROOT" in body["reason"]


def _http(monkeypatch, sdk, start):
    monkeypatch.setattr(config, "EMULATOR_API_URL", "http://127.0.0.1:9999")
    monkeypatch.setattr(dev, "api_start", start)
    monkeypatch.setattr(dev, "get_client", lambda: object())


def test_http_dead_session_falls_back_to_local_sdk(monkeypatch, sdk):
    _http(monkeypatch, sdk, lambda session, timeout=None: {"serial": "emulator-5554", "port": 5554,
                                                            "pid": None, "status": "dead"})
    body = json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)
    assert body["status"] == "booted"
    assert any(c[0] == "SPAWN" for c in sdk.calls)


def test_http_dead_session_without_sdk_fails_clearly(monkeypatch, sdk):
    _http(monkeypatch, sdk, lambda session, timeout=None: {"serial": "emulator-5554", "pid": None})
    monkeypatch.setattr(emu, "find_emulator_binary", lambda: None)
    body = json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)
    assert body["status"] == "failed"
    assert "dead" in body["reason"] and "EMULATOR_API_URL" in body["reason"]


def test_http_error_falls_back(monkeypatch, sdk):
    def boom(session, timeout=None):
        raise RuntimeError("Cannot reach emulator API")
    _http(monkeypatch, sdk, boom)
    assert json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)["status"] == "booted"


def test_http_no_serial_falls_back(monkeypatch, sdk):
    _http(monkeypatch, sdk, lambda session, timeout=None: {})
    assert json.loads(tools.handle_start_emulator({"avd": "Pixel_7"})[0].text)["status"] == "booted"


def test_http_never_booting_device_returns_booting(monkeypatch, sdk):
    _http(monkeypatch, sdk, lambda session, timeout=None: {"serial": "emulator-5560", "port": 5560, "pid": 42})
    seen = {}

    def never(client, serial, timeout=120):
        seen["timeout"] = timeout
        raise RuntimeError("Timed out")

    monkeypatch.setattr(dev, "wait_for_device", never)
    monkeypatch.setattr(config, "START_DEADLINE", 30)
    body = json.loads(tools.handle_start_emulator({})[0].text)
    assert body["status"] == "booting" and body["serial"] == "emulator-5560"
    assert seen["timeout"] <= 30


def test_api_request_socket_timeout_is_runtime_error(monkeypatch):
    monkeypatch.setattr(config, "EMULATOR_API_URL", "http://127.0.0.1:9")

    def slow(*a, **k):
        raise TimeoutError("timed out")

    monkeypatch.setattr(dev.urllib.request, "urlopen", slow)
    with pytest.raises(RuntimeError, match="did not answer"):
        dev.api_start("s", timeout=1)
