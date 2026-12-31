"""Opt-in UI dump backend: the uiautomator2 server (#36).

Used only when ``ANDROID_AUTOMATION_UI_BACKEND=server``. The optional
``uiautomator2`` library is imported here, lazily, and only its dump is used.

A server is kept per serial and stopped when this process gives the device up
(``device.release_lease``), after DEVICE_LEASE_TTL without a dump, and at exit.
Only a server this process started is ever stopped.

The old ``uiautomator dump`` waited for an idle screen; the server does not, so
``dump`` returns a *settled* tree (see ``_settle``).
"""

from __future__ import annotations

import atexit
import re
import socket
import threading
import time

import adbutils

from . import config, device as dev
from .device_errors import (
    DeviceUnreachable, is_device_unreachable, is_transient_device_loss)

# ── Settling ────────────────────────────────────────────────────────────────
# Measured on an API 34 emulator with the default animation scales, taps in
# Settings: two equal dumps returned an unfinished screen in 4 of 11 reads, none
# with the grace and quiet times below. The final screen appeared up to 1.3 s
# after the tap (a single dump can block that long while the screen changes).
# So right after an input, two equal dumps are not enough.
SETTLE_GAP_S = 0.1
SETTLE_GRACE_S = 1.0         # after an input, accept nothing earlier than this
SETTLE_QUIET_S = 0.5         # ... and the tree must have been equal this long
SETTLE_RECENT_INPUT_S = 2.0  # a read starting later than this needs 2 equal dumps
SETTLE_CAP_S = 5.0           # still changing: return the last tree (10x slow
                             # animations needed up to 4.9 s, 5x up to 4.0 s)

COOLDOWN_S = 60.0            # after a failure, use the old dump this long
REQUEST_TIMEOUT_S = 10.0
START_TIMEOUT_S = 15.0       # bound on each adb operation while starting
STOP_TIMEOUT_S = 3.0

_SERVER_CLASS = "com.github.uiautomator2.Console"

# Shell commands that can change the screen. Reads (dumps, screencap, dumpsys,
# logcat, pidof...) must not match, or every read would wait out the grace time.
_INPUT_CMD = re.compile(
    r"(?:^|[;&|]\s*)(?:input\s|monkey\s|uinput\s|reboot\b|svc\s|"
    r"am\s+(?:start|start-activity|force-stop|broadcast|kill)\b|"
    r"cmd\s+(?:statusbar|activity|uimode)\b|pm\s+(?:clear|install|uninstall)\b|"
    r"wm\s+(?:dismiss-keyguard|(?:size|density)\s+\S)|settings\s+put\s|"
    r"ime\s+(?:set|enable|disable)\b|emu\s+avd\s+snapshot\s+load\b)")


class _Released(RuntimeError):
    """The device was given up while a read was still running."""


class _State:
    def __init__(self):
        self.lock = threading.RLock()  # server start and stop
        self.client = None
        self.generation = 0            # bumped by stop(): older reads must end
        self.failed_until = 0.0
        self.last_input: float | None = None
        self.idle_timer: threading.Timer | None = None


_states: dict[str, _State] = {}
_states_guard = threading.Lock()
_missing_library = False
_closed = False


def _state(serial: str) -> _State:
    with _states_guard:
        return _states.setdefault(serial, _State())


def note_input(serial: str, cmd) -> None:
    """Remember when a command that can change the screen was last sent."""
    text = " ".join(map(str, cmd)) if isinstance(cmd, (list, tuple)) else str(cmd)
    if _INPUT_CMD.search(text):
        _state(serial).last_input = time.monotonic()


# ── Client ──────────────────────────────────────────────────────────────────

class _BoundedDevice(adbutils.AdbDevice):
    """An AdbDevice whose sockets always carry a timeout."""

    def open_transport(self, command=None, timeout=None):
        limit = REQUEST_TIMEOUT_S if timeout is None else min(timeout, REQUEST_TIMEOUT_S)
        return super().open_transport(command, timeout=limit)


class _U2Client:
    """The uiautomator2 server of one device: start, dump, stop."""

    def __init__(self, serial: str):
        from uiautomator2 import core

        class Server(core.BasicUiautomatorServer):
            def __init__(self, *args, **kwargs):
                try:
                    super().__init__(*args, **kwargs)
                except BaseException:
                    process = getattr(self, "_process", None)
                    if process is not None:  # do not leave a half-started server
                        process.kill()
                    raise

            def _reconnect_device(self, force=False):
                # The library would reconnect through adbutils' default adb
                # server, not ours. Retry on the same handle instead.
                return self._dev

        self._core = core
        client = dev.get_client()
        self._dev = _BoundedDevice(client, serial=serial)
        self._server = Server(adbutils.AdbDevice(client, serial=serial),
                              timeout=START_TIMEOUT_S)
        atexit.unregister(self._server.stop_uiautomator)  # stop() is ours
        self._pid = self._find_pid() if self._server._process is not None else None

    def _find_pid(self) -> str | None:
        try:
            out = self._dev.shell(
                # Not the `sh -c` around it, whose command line holds the same text.
                f"ps -A -o PID,ARGS | grep '^ *[0-9]* app_process / {_SERVER_CLASS}'",
                timeout=STOP_TIMEOUT_S)
        except Exception:
            return None
        pids = [line.split()[0] for line in out.splitlines() if line.split()]
        return pids[0] if len(pids) == 1 and pids[0].isdigit() else None

    def dump(self) -> str:
        # [compressed, max_depth, root_in_active_window]. The private call skips
        # the library's own restart, so that restarts stay under our control.
        return self._core._jsonrpc_call(
            self._dev, self._core.DEFAULT_SERVER_PORT, "dumpWindowHierarchy",
            [False, 50, True], REQUEST_TIMEOUT_S, False)

    def stop(self) -> None:
        """Kill the server if this client started it, and wait until it is gone."""
        process, self._server._process = self._server._process, None
        if process is None:
            return  # it was already running: another process's server
        killed = False
        if self._pid:
            try:
                self._dev.shell(
                    f"grep -q {_SERVER_CLASS} /proc/{self._pid}/cmdline "
                    f"&& kill -9 {self._pid}", timeout=STOP_TIMEOUT_S)
                killed = True
            except Exception:
                pass
        try:
            process._conn.conn.shutdown(socket.SHUT_RDWR)  # wakes the reader
        except Exception:
            pass
        try:
            process.kill()
        except Exception:
            pass
        if not killed:
            # Closing the stream alone takes the device a second or two.
            deadline = time.monotonic() + STOP_TIMEOUT_S
            while time.monotonic() < deadline and self._server._check_alive(self._dev):
                time.sleep(0.2)


_client_factory = _U2Client


# ── Lifecycle ───────────────────────────────────────────────────────────────

def _stop_locked(serial: str, state: _State) -> None:
    client, state.client = state.client, None
    if state.idle_timer is not None:
        state.idle_timer.cancel()
        state.idle_timer = None
    if client is None:
        return
    try:
        client.stop()
    except Exception as exc:
        dev.log("WARNING", f"Could not stop the UI server on {serial}: {exc}")


def stop(serial: str) -> None:
    """Stop this process's server on `serial` (no-op when there is none)."""
    with _states_guard:
        state = _states.get(serial)
    if state is None:
        return
    state.generation += 1
    with state.lock:
        _stop_locked(serial, state)


def stop_all() -> None:
    global _closed
    _closed = True
    for serial in list(_states):
        stop(serial)


atexit.register(stop_all)


def _arm_idle_stop(serial: str, state: _State) -> None:
    """Never outlive the lease: stop after DEVICE_LEASE_TTL without a dump."""
    with state.lock:
        if state.client is None:
            return
        if state.idle_timer is not None:
            state.idle_timer.cancel()
        state.idle_timer = threading.Timer(config.DEVICE_LEASE_TTL, stop, (serial,))
        state.idle_timer.daemon = True
        state.idle_timer.start()


def _client(serial: str, state: _State, generation: int):
    with state.lock:
        if _closed or state.generation != generation:
            raise _Released(f"device {serial} was released while reading its screen")
        if state.client is None:
            state.client = _client_factory(serial)
        return state.client


# ── Dump ────────────────────────────────────────────────────────────────────

def _settle(client, state: _State, generation: int) -> str:
    """Dump until the screen holds still.

    Two equal dumps SETTLE_GAP_S apart. When the read starts soon after an
    input, both may still show the old or a half-loaded screen, so it also waits
    until SETTLE_GRACE_S after the input and SETTLE_QUIET_S without a change.
    After SETTLE_CAP_S the last tree is returned as it is.
    """
    def snapshot() -> str:
        if state.generation != generation:
            raise _Released("device was released while reading its screen")
        return client.dump()

    start = time.monotonic()
    recent = (state.last_input is not None
              and start - state.last_input < SETTLE_RECENT_INPUT_S)
    last = snapshot()
    since = time.monotonic()
    while True:
        time.sleep(SETTLE_GAP_S)
        tree = snapshot()
        now = time.monotonic()
        if tree != last:
            last, since = tree, now
        elif "<node" in tree and (not recent or (
                now - state.last_input >= SETTLE_GRACE_S
                and now - since >= SETTLE_QUIET_S)):
            return tree
        if now - start >= SETTLE_CAP_S:
            if "<node" not in last:
                raise RuntimeError("the UI server returned an empty hierarchy")
            return last


def _probe(device) -> Exception | None:
    """The error of a trivial shell command, or None when the device answers."""
    try:
        device.shell("echo alive", timeout=3)
    except Exception as exc:
        return exc
    return None


def dump(device) -> str | None:
    """The settled view tree from the server, or None to use the old dump.

    None is only returned once this process's server on the device is stopped.
    A lost device raises DeviceUnreachable.
    """
    global _missing_library
    serial = device.serial
    state = _state(serial)
    if _missing_library or time.monotonic() < state.failed_until:
        return None
    generation = state.generation
    error: Exception | None = None
    for attempt in (1, 2):  # the second one after a restart
        client = None
        try:
            client = _client(serial, state, generation)
            tree = _settle(client, state, generation)
            _arm_idle_stop(serial, state)
            return tree
        except _Released:
            raise
        except ImportError as exc:
            _missing_library = True
            dev.log("WARNING", "ANDROID_AUTOMATION_UI_BACKEND=server needs the "
                    f"'server' extra (pip install 'android-automation-mcp[server]'): {exc}. "
                    "Using uiautomator dump.")
            return None
        except Exception as exc:
            error = exc
        lost = _probe(device)
        if state.generation != generation:
            raise _Released(f"device {serial} was released while reading its screen")
        with state.lock:
            if state.client is client:
                _stop_locked(serial, state)
        if lost is not None:
            if is_transient_device_loss(lost):
                return None  # the old dump retries a reconnecting device
            if is_device_unreachable(lost):
                raise DeviceUnreachable(
                    f"device unreachable: {type(lost).__name__}: {lost}") from lost
        dev.log("WARNING", f"UI server on {serial} failed (attempt {attempt}): "
                f"{type(error).__name__}: {error}")
        if client is None:
            break  # it could not start: a second try would not either
    with state.lock:
        _stop_locked(serial, state)
    state.failed_until = time.monotonic() + COOLDOWN_S
    dev.log("WARNING", f"Using uiautomator dump on {serial} for {COOLDOWN_S:g}s")
    return None
