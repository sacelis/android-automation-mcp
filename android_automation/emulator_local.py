"""Start and stop emulators with the Android SDK on this machine.

No helper service is needed: the `emulator` binary from the SDK boots the AVD
detached, and `adb` reports when it has finished booting. Every subprocess call
goes through `_run` / `_spawn` so tests can fake them.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from . import config


class EmulatorError(RuntimeError):
    """A start/stop failure with a message meant for the caller to read."""


_SDK_HINT = ("Set ANDROID_SDK_ROOT (or ANDROID_HOME) to your Android SDK directory, "
             "or put the SDK's emulator/ directory on PATH.")


def find_emulator_binary() -> str | None:
    """`$ANDROID_SDK_ROOT/emulator/emulator`, then `$ANDROID_HOME/...`, then PATH."""
    for var in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        root = os.environ.get(var, "").strip()
        if not root:
            continue
        candidate = Path(root) / "emulator" / "emulator"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("emulator")


def _require_binary() -> str:
    binary = find_emulator_binary()
    if binary is None:
        raise EmulatorError(f"Android emulator binary not found. {_SDK_HINT}")
    return binary


def _adb() -> str:
    root = os.environ.get("ANDROID_SDK_ROOT", "").strip() or os.environ.get("ANDROID_HOME", "").strip()
    if root:
        candidate = Path(root) / "platform-tools" / "adb"
        if candidate.is_file():
            return str(candidate)
    return "adb"


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def _spawn(argv: list[str], log_path: Path) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)


def list_avds() -> list[str]:
    binary = _require_binary()
    try:
        out = _run([binary, "-list-avds"], timeout=30)
    except subprocess.TimeoutExpired:
        raise EmulatorError("`emulator -list-avds` timed out.")
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def choose_avd(requested: str = "") -> str:
    """The AVD to boot: the requested one, else EMULATOR_AVD, else the only one."""
    name = (requested or config.EMULATOR_AVD or "").strip()
    avds = list_avds()
    if name:
        return _check_known(name, avds)
    if len(avds) == 1:
        return avds[0]
    if not avds:
        raise EmulatorError("No AVDs are defined. Create one in Android Studio "
                            "(Device Manager) or with avdmanager, then retry.")
    raise EmulatorError("Several AVDs exist, so one must be chosen: pass avd=<name> "
                        "or set EMULATOR_AVD. Available: " + ", ".join(avds) + ".")


def _check_known(name: str, avds: list[str]) -> str:
    if name in avds:
        return name
    available = ", ".join(avds) if avds else "(none defined)"
    raise EmulatorError(f"Unknown AVD '{name}'. Available AVDs: {available}.")


def _emulator_serials() -> dict[str, str]:
    """serial -> adb state for every emulator-* entry in `adb devices`."""
    out = _run([_adb(), "devices"], timeout=10).stdout
    result = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("emulator-"):
            result[parts[0]] = parts[1]
    return result


def _boot_completed(serial: str) -> bool:
    try:
        out = _run([_adb(), "-s", serial, "shell", "getprop", "sys.boot_completed"], timeout=10)
    except subprocess.TimeoutExpired:
        return False
    return out.stdout.strip() == "1"


def _extra_args() -> list[str]:
    return shlex.split(config.EMULATOR_EXTRA_ARGS or "")


def start(avd: str, extra_args: list[str] | None = None,
          timeout: float | None = None) -> dict:
    """Boot `avd` detached and wait up to the start deadline for `sys.boot_completed`.

    The wait is `timeout` (default EMULATOR_BOOT_TIMEOUT) capped by
    EMULATOR_START_DEADLINE, so the MCP call never blocks past the client limit (#2).
    Returns {"status": "booted"|"booting", "serial", "avd", "boot_seconds", "log"}.
    "booting" means the emulator process is alive but not booted yet (`serial` is
    None until adb lists it); confirm with list_devices. Raises EmulatorError on an
    unknown AVD, a missing binary or an early exit.
    """
    binary = _require_binary()
    _check_known(avd, list_avds())
    if timeout is None:
        timeout = config.BOOT_TIMEOUT
    timeout = max(1, min(timeout, config.START_DEADLINE))
    if extra_args is None:
        extra_args = _extra_args()

    log_path = Path(config.SCREENSHOT_DIR) / f"emulator-{avd}.log"
    before = set(_emulator_serials())
    seen_new: str | None = None
    started = time.monotonic()
    proc = _spawn([binary, "-avd", avd, *extra_args], log_path)

    deadline = started + timeout
    while True:
        if proc.poll() is not None:
            raise EmulatorError(f"The emulator for AVD '{avd}' exited with code "
                                f"{proc.returncode} before booting. See {log_path}.")
        for serial, state in _emulator_serials().items():
            if serial in before:
                continue
            seen_new = serial
            if state != "device":
                continue
            if _boot_completed(serial):
                return {"status": "booted", "serial": serial, "avd": avd,
                        "boot_seconds": round(time.monotonic() - started, 1),
                        "log": str(log_path)}
        if time.monotonic() >= deadline:
            return {"status": "booting", "serial": seen_new, "avd": avd,
                    "boot_seconds": round(time.monotonic() - started, 1),
                    "log": str(log_path),
                    "message": (f"AVD '{avd}' was still booting after {timeout:g}s. The emulator "
                                "keeps running; confirm with list_devices, or use "
                                "emulator(action=\"stop\") to stop it.")}
        time.sleep(2)


def stop(serial: str) -> dict:
    """`adb -s <serial> emu kill`."""
    if not serial:
        raise EmulatorError("No emulator serial to stop. Pass serial=<emulator-NNNN>.")
    try:
        out = _run([_adb(), "-s", serial, "emu", "kill"], timeout=30)
    except subprocess.TimeoutExpired:
        raise EmulatorError(f"`adb -s {serial} emu kill` timed out.")
    if out.returncode != 0:
        detail = (out.stderr or out.stdout).strip()
        raise EmulatorError(f"Could not stop {serial}: {detail or 'adb failed'}")
    return {"status": "stopped", "serial": serial}
