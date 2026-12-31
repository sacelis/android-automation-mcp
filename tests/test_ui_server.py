"""The opt-in uiautomator2 server backend (#36).

Fakes only: no device, no emulator, and no uiautomator2 library. Time is a fake
clock, so settling is checked against exact timelines.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest
from adbutils.errors import AdbError

from android_automation import config, device as dev, session_scope, tools, ui_server, view_tree
from android_automation.device_errors import DeviceUnreachable

SERIAL = "emulator-5554"
OTHER = "emulator-5556"


def xml(text):
    return f'<?xml version="1.0"?><hierarchy><node text="{text}"/></hierarchy>'


EMPTY = '<?xml version="1.0"?><hierarchy rotation="0" />'
DUMPED = xml("from uiautomator dump")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Device:
    """The adb handle: records commands and answers the old dump."""

    def __init__(self, serial=SERIAL, events=None):
        self.serial = serial
        self.commands = []
        self.events = events if events is not None else []
        self.error = None          # raised by every shell command
        self.dump_output = DUMPED
        self.server_running = False

    def shell(self, cmd, timeout=None):
        self.commands.append(cmd)
        if self.error:
            raise self.error
        if "uiautomator dump" in cmd:
            self.events.append("old dump")
            return self.dump_output
        if cmd.startswith("ps "):
            return ("app_process / com.github.uiautomator2.Console -p 9008"
                    if self.server_running else "")
        return "alive"


class Server:
    """A fake client. `screen(now)` is what the device shows at a given time."""

    def __init__(self, env, serial, screen):
        self.env, self.serial, self.screen = env, serial, screen
        self.dumps = 0

    def dump(self):
        self.dumps += 1
        result = self.screen(self.env.clock.now)
        self.env.clock.now += 0.07
        if isinstance(result, BaseException):
            raise result
        return result

    def stop(self):
        self.env.events.append(f"stop {self.serial}")


class Env:
    def __init__(self):
        self.clock = Clock()
        self.events = []
        self.devices = {}
        self.current = SERIAL
        self.screens = {}          # serial -> [screen of 1st server, 2nd, ...]
        self.servers = []
        self.start_error = None
        self.starts = 0

    def device(self, serial=SERIAL):
        return self.devices.setdefault(serial, Device(serial, self.events))

    def factory(self, serial):
        self.starts += 1
        if self.start_error:
            raise self.start_error
        screens = self.screens.get(serial) or [lambda now: xml(serial)]
        screen = screens.pop(0) if len(screens) > 1 else screens[0]
        self.events.append(f"start {serial}")
        self.servers.append(Server(self, serial, screen))
        return self.servers[-1]


@pytest.fixture
def env(monkeypatch):
    e = Env()
    monkeypatch.setattr(config, "UI_BACKEND", "server")
    monkeypatch.setattr(config, "DEVICE_LEASE_TTL", 300)
    monkeypatch.setattr(ui_server, "time", e.clock)
    monkeypatch.setattr(ui_server, "_client_factory", e.factory)
    monkeypatch.setattr(ui_server, "_missing_library", False)
    monkeypatch.setattr(ui_server, "_closed", False)
    monkeypatch.setattr(view_tree, "get_device", lambda: e.device(e.current))
    monkeypatch.setattr(view_tree.time, "sleep", lambda s: None)
    monkeypatch.setattr(view_tree, "_warned_backend", False)
    ui_server._states.clear()
    yield e
    for serial in list(ui_server._states):
        ui_server.stop(serial)
    ui_server._states.clear()


def at(*timeline):
    """A screen that changes at given times: (from_seconds, content), ..."""
    def screen(now):
        shown = timeline[0][1]
        for start, content in timeline:
            if now - 1000.0 >= start - 1e-9:
                shown = content
        return shown
    return screen


# ── Backend selection ───────────────────────────────────────────────────────


def test_dump_backend_is_the_default_and_issues_only_the_old_command(monkeypatch):
    monkeypatch.delenv("ANDROID_AUTOMATION_UI_BACKEND", raising=False)
    monkeypatch.setattr(config, "_FILE_CONFIG", {})
    assert config._compute_config()["UI_BACKEND"] == "dump"


def test_dump_backend_never_imports_the_server_module():
    code = """
import sys
from android_automation import config, device, view_tree
class D:
    serial = "emulator-5554"
    commands = []
    def shell(self, cmd, timeout=None):
        self.commands.append(cmd)
        return '<?xml version="1.0"?><hierarchy/>'
d = D()
view_tree.get_device = lambda: d
device._watch(d.serial, d)
view_tree.get_view_xml()
d.shell("input tap 1 1")
device.release_lease(d.serial)
assert len(d.commands) == 2 and "uiautomator dump" in d.commands[0]
assert "android_automation.ui_server" not in sys.modules
assert "uiautomator2" not in sys.modules
"""
    root = Path(__file__).resolve().parent.parent
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(root),
           "ANDROID_AUTOMATION_UI_BACKEND": "dump"}
    import os
    env.update({k: os.environ[k] for k in ("HOME", "SCREENSHOT_DIR", "DEVICE_LEASES_DIR",
                                           "ADB_SERVER_PORT") if k in os.environ})
    done = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(root),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("env_value,file_value,expected", [
    (" Server ", None, "server"), ("", None, "dump"),
    (None, "server", "server"), ("dump", "server", "dump"),
])
def test_setting_from_env_and_config_file(monkeypatch, env_value, file_value, expected):
    monkeypatch.delenv("ANDROID_AUTOMATION_UI_BACKEND", raising=False)
    if env_value is not None:
        monkeypatch.setenv("ANDROID_AUTOMATION_UI_BACKEND", env_value)
    monkeypatch.setattr(config, "_FILE_CONFIG",
                        {"ANDROID_AUTOMATION_UI_BACKEND": file_value} if file_value else {})
    assert config._compute_config()["UI_BACKEND"] == expected


def test_unknown_value_is_logged_once_and_uses_dump(env, monkeypatch):
    logged = []
    monkeypatch.setattr(config, "UI_BACKEND", "serve")
    monkeypatch.setattr(view_tree, "log", lambda level, message: logged.append(message))
    assert view_tree.get_view_xml() == DUMPED
    assert view_tree.get_view_xml() == DUMPED
    assert env.starts == 0 and len(logged) == 1 and "serve" in logged[0]


# ── Library missing, start failure, restart ─────────────────────────────────


def test_missing_library_falls_back_and_logs_once(env, monkeypatch):
    logged = []
    monkeypatch.setattr(dev, "log", lambda level, message: logged.append(message))
    monkeypatch.setattr(ui_server, "_client_factory", ui_server._U2Client)
    monkeypatch.setitem(sys.modules, "uiautomator2", None)  # import raises
    assert view_tree.get_view_xml() == DUMPED
    env.clock.now += ui_server.COOLDOWN_S * 10
    assert view_tree.get_view_xml() == DUMPED
    assert len(logged) == 1 and "[server]" in logged[0]


def test_start_failure_falls_back_and_cools_down(env):
    env.start_error = RuntimeError("server not ready")
    assert view_tree.get_view_xml() == DUMPED
    assert view_tree.get_view_xml() == DUMPED
    assert env.starts == 1
    env.clock.now += ui_server.COOLDOWN_S + 1
    env.start_error = None
    assert view_tree.get_view_xml() == xml(SERIAL)
    assert env.starts == 2


def test_failed_dump_restarts_the_server_once(env):
    env.screens[SERIAL] = [lambda now: RuntimeError("boom"), lambda now: xml("back")]
    assert view_tree.get_view_xml() == xml("back")
    assert env.events == [f"start {SERIAL}", f"stop {SERIAL}", f"start {SERIAL}"]


def test_server_is_stopped_before_the_old_dump_runs(env):
    env.screens[SERIAL] = [lambda now: RuntimeError("boom")]
    assert view_tree.get_view_xml() == DUMPED
    assert env.events == [f"start {SERIAL}", f"stop {SERIAL}",
                          f"start {SERIAL}", f"stop {SERIAL}", "old dump"]
    assert view_tree.get_view_xml() == DUMPED  # cooldown: no new start
    assert env.starts == 2


def test_empty_hierarchy_is_a_failure(env):
    env.screens[SERIAL] = [lambda now: EMPTY]
    assert view_tree.get_view_xml() == DUMPED


# ── Device loss ─────────────────────────────────────────────────────────────


def _lose(env, error):
    device = env.device()

    def screen(now):
        device.error = error
        return RuntimeError("HTTP request failed")
    env.screens[SERIAL] = [screen]
    return device


def test_lost_device_is_unreachable_without_fallback(env):
    _lose(env, AdbError("device 'emulator-5554' not found"))
    with pytest.raises(DeviceUnreachable):
        view_tree.get_view_xml()
    assert "old dump" not in env.events and env.starts == 1
    assert env.events[-1] == f"stop {SERIAL}"


def test_offline_blip_uses_the_old_dump_retries_without_cooldown(env):
    device = _lose(env, AdbError("device offline"))
    with pytest.raises(DeviceUnreachable):
        view_tree.get_view_xml()      # still offline: the old dump's bounded retry
    assert env.starts == 1
    device.error = None
    env.screens[SERIAL] = [lambda now: xml("back")]
    assert view_tree.get_view_xml() == xml("back")


# ── "Killed": another session's server ──────────────────────────────────────


def test_killed_dump_with_a_running_server_names_the_cause(env, monkeypatch):
    monkeypatch.setattr(config, "UI_BACKEND", "dump")
    device = env.device()
    device.dump_output = "Killed \ncat: /data/local/tmp/ui.xml: No such file or directory"
    device.server_running = True
    with pytest.raises(view_tree.UiServerConflict) as info:
        view_tree.get_view_xml()
    assert "ANDROID_AUTOMATION_UI_BACKEND=server" in str(info.value)
    assert env.events == ["old dump"]                       # no retries
    assert not any(c.startswith(("pkill", "kill ")) for c in device.commands)


def test_killed_dump_without_a_server_is_the_usual_failure(env, monkeypatch):
    monkeypatch.setattr(config, "UI_BACKEND", "dump")
    device = env.device()
    device.dump_output = "Killed \ncat: /data/local/tmp/ui.xml: No such file or directory"
    with pytest.raises(RuntimeError) as info:
        view_tree.get_view_xml()
    assert not isinstance(info.value, view_tree.UiServerConflict)
    assert "after 3 attempts" in str(info.value)


def test_other_dump_errors_do_not_look_for_a_server(env, monkeypatch):
    monkeypatch.setattr(config, "UI_BACKEND", "dump")
    device = env.device()
    device.dump_output = "ERROR: could not get idle state."
    with pytest.raises(RuntimeError):
        view_tree.get_view_xml()
    assert not any(c.startswith("ps ") for c in device.commands)


# ── Lifecycle ───────────────────────────────────────────────────────────────


def test_releasing_the_lease_stops_the_server_before_the_lock_goes(env, monkeypatch):
    dev.acquire_lease(SERIAL)
    view_tree.get_view_xml()
    held = []
    monkeypatch.setattr(env.servers[0], "stop", lambda: held.append(dev._is_lease_ours(SERIAL)))
    dev.release_lease(SERIAL)
    assert held == [True] and not dev._is_lease_ours(SERIAL)


def test_flow_run_scope_stops_the_server_it_acquired(env):
    with dev.run_lease_scope():
        dev.acquire_lease(SERIAL)
        view_tree.get_view_xml()
        view_tree.get_view_xml()
        assert env.starts == 1 and f"stop {SERIAL}" not in env.events
    assert env.events[-1] == f"stop {SERIAL}"


def test_select_device_stops_the_server_of_the_device_it_leaves(env, monkeypatch):
    monkeypatch.setattr(config, "PINNED_SERIAL", "")
    monkeypatch.setattr(dev, "list_all_devices",
                        lambda: [{"serial": SERIAL}, {"serial": OTHER}])
    monkeypatch.setattr(dev, "ensure_device", lambda serial, set_default=True: env.device(serial))
    monkeypatch.setattr(tools, "_fetch_device_info", lambda device: None)
    token = session_scope.begin_call("ses_A")
    try:
        session_scope.remember(SERIAL)
        view_tree.get_view_xml()
        try:
            tools.handle_select_device({"serial": OTHER})
        finally:
            dev.release_lease(OTHER)
    finally:
        session_scope.end_call(token)
    assert f"stop {SERIAL}" in env.events


def test_two_serials_have_their_own_servers(env):
    assert view_tree.get_view_xml() == xml(SERIAL)
    env.current = OTHER
    assert view_tree.get_view_xml() == xml(OTHER)
    dev.release_lease(OTHER)
    env.current = SERIAL
    assert view_tree.get_view_xml() == xml(SERIAL)
    assert env.events == [f"start {SERIAL}", f"start {OTHER}", f"stop {OTHER}"]


def test_exit_stops_every_server_and_starts_no_new_one(env):
    view_tree.get_view_xml()
    env.current = OTHER
    view_tree.get_view_xml()
    ui_server.stop_all()
    assert {f"stop {SERIAL}", f"stop {OTHER}"} <= set(env.events)
    with pytest.raises(RuntimeError, match="released"):
        view_tree.get_view_xml()
    assert env.starts == 2


def test_idle_server_stops_after_the_lease_ttl(env, monkeypatch):
    timers = []

    class Timer:
        def __init__(self, interval, function, args):
            self.interval, self.function, self.args = interval, function, args
            self.cancelled = False
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(ui_server.threading, "Timer", Timer)
    view_tree.get_view_xml()
    view_tree.get_view_xml()
    assert [t.interval for t in timers] == [300, 300]
    assert timers[0].cancelled and not timers[1].cancelled
    timers[1].function(*timers[1].args)
    assert env.events[-1] == f"stop {SERIAL}"


def test_read_abandoned_by_a_release_does_not_restart_the_server(env):
    entered, go = threading.Event(), threading.Event()

    def screen(now):
        entered.set()
        assert go.wait(5)
        return RuntimeError("connection closed")

    env.screens[SERIAL] = [screen]
    errors = []

    def read():
        try:
            view_tree.get_view_xml()
        except RuntimeError as exc:
            errors.append(str(exc))

    thread = threading.Thread(target=read)
    thread.start()
    assert entered.wait(5)
    dev.release_lease(SERIAL)
    go.set()
    thread.join(5)
    assert env.starts == 1 and len(errors) == 1 and "released" in errors[0]
    assert "old dump" not in env.events


# ── Only a server this process started is stopped ───────────────────────────


@pytest.mark.parametrize("already_running", [False, True])
def test_client_stops_only_the_server_it_started(env, monkeypatch, already_running):
    killed, commands = [], []

    class Process:
        _conn = types.SimpleNamespace(conn=types.SimpleNamespace(shutdown=lambda how: None))

        def kill(self):
            killed.append(True)

    class Server:
        def __init__(self, device, timeout=None):
            self._process = None if already_running else Process()

        def stop_uiautomator(self, wait=True):
            pass

    core = types.SimpleNamespace(BasicUiautomatorServer=Server)
    monkeypatch.setitem(sys.modules, "uiautomator2", types.SimpleNamespace(core=core))

    def shell(self, cmd, timeout=None, **kwargs):
        commands.append(cmd)
        return "  4321 app_process / com.github.uiautomator2.Console -p 9008"

    monkeypatch.setattr(ui_server._BoundedDevice, "shell", shell)
    client = ui_server._U2Client(SERIAL)
    client.stop()
    client.stop()
    if already_running:
        assert commands == [] and killed == []
    else:
        assert killed == [True]
        assert [c for c in commands if "kill -9 4321" in c] == [commands[-1]]


# ── Settling ────────────────────────────────────────────────────────────────


def _read(env, screen):
    env.screens[SERIAL] = [screen]
    started = env.clock.now
    tree = view_tree.get_view_xml()
    return tree, env.clock.now - started


def _tap(env):
    device = env.device()
    dev._watch(SERIAL, device)
    device.shell("input tap 10 20")


def test_without_recent_input_two_equal_dumps_are_enough(env):
    tree, took = _read(env, lambda now: xml("A"))
    assert tree == xml("A") and env.servers[0].dumps == 2
    assert took == pytest.approx(2 * 0.07 + 0.1)


def test_old_input_does_not_slow_a_read(env):
    _tap(env)
    env.clock.now += ui_server.SETTLE_RECENT_INPUT_S
    _, took = _read(env, lambda now: xml("A"))
    assert took == pytest.approx(0.24)


def test_slow_app_keeping_the_old_screen_after_a_tap(env):
    _tap(env)
    tree, took = _read(env, at((0, xml("old")), (0.8, xml("new"))))
    assert tree == xml("new")
    assert 0.8 + ui_server.SETTLE_QUIET_S <= took < 1.8


def test_unchanged_screen_is_accepted_after_the_grace_time(env):
    _tap(env)
    tree, took = _read(env, lambda now: xml("same"))
    assert tree == xml("same")
    assert ui_server.SETTLE_GRACE_S <= took < 1.3


def test_partial_change_then_navigation(env):
    _tap(env)
    tree, _ = _read(env, at((0, xml("old")), (0.1, xml("pressed")), (0.6, xml("loading")),
                            (1.05, xml("new"))))
    assert tree == xml("new")


def test_endless_animation_returns_the_last_tree_at_the_cap(env):
    ticks = iter(range(10_000))
    tree, took = _read(env, lambda now: xml(f"clock {next(ticks)}"))
    assert "clock" in tree
    assert ui_server.SETTLE_CAP_S <= took < ui_server.SETTLE_CAP_S + 0.5


@pytest.mark.parametrize("cmd,is_input", [
    ("input tap 1 2", True), ("input keyevent 4", True), ("input text a", True),
    ("am start -n com.example.app/.Main", True), ("am force-stop com.example.app", True),
    ("monkey -p com.example.app 1", True), ("uinput /data/local/tmp/p 2>&1; echo", True),
    ("pm clear com.example.app", True), ("wm dismiss-keyguard", True),
    ("echo x; input swipe 1 2 3 4", True), (["am", "start", "-W"], True),
    ("echo alive", False), ("screencap -p", False), ("wm size", False),
    ("dumpsys input_method", False), ("settings get secure default_input_method", False),
    ("rm -f /data/local/tmp/ui.xml; uiautomator dump /data/local/tmp/ui.xml", False),
    ("logcat -d -v epoch", False), ("ps -A -o ARGS", False), ("pidof com.example.app", False),
])
def test_which_commands_count_as_input(env, cmd, is_input):
    ui_server.note_input(SERIAL, cmd)
    state = ui_server._states.get(SERIAL)
    assert (state is not None and state.last_input is not None) is is_input


def test_input_on_one_device_does_not_slow_the_other(env):
    _tap(env)
    env.current = OTHER
    started = env.clock.now
    view_tree.get_view_xml()
    assert env.clock.now - started == pytest.approx(0.24)
