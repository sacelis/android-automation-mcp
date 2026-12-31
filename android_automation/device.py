from __future__ import annotations

import json
import os
import re
import socket
import sys
import time
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

import adbutils

from . import config, session_scope
from .device_errors import DeviceUnreachable

adb_client: adbutils.AdbClient | None = None

# ── Multi-device state (#29, #31) ──────────────────────────────────────────
# OpenCode gives concurrent sessions in one directory a SINGLE MCP process, so
# process-global "the device" is a variable those sessions fight over. All
# device-dependent state below is therefore keyed by serial, the active device
# is selected per client session (session_scope), and every tool call can name
# its target through the optional `serial` argument (routed via the
# _route_serial ContextVar in the dispatcher).

# Live device handles, one per serial (kept alive-checked by the _ensure_* fns).
_device_cache: dict[str, adbutils.AdbDevice] = {}
# "usb" | "emulator" per serial we have resolved this session.
_device_types: dict[str, str] = {}

# Saved device settings per serial, so a session that dimmed/extended two
# devices restores each one's own values (never crosses devices).
_original_screen_timeout: dict[str, int] = {}
_original_brightness: dict[str, int] = {}
_original_brightness_mode: dict[str, int] = {}

# Serials whose lease this process currently holds; released on exit.
_held_serials: set[str] = set()

# Leases newly acquired inside the current `run_lease_scope()` (a flow run).
# A ContextVar, not a global: concurrent sessions in this process don't see
# each other's runs, and step threads that copy the context share the list.
_scope_acquired: ContextVar[list[str] | None] = ContextVar("aa_scope_acquired", default=None)


LOG_FILE = config.SCREENSHOT_DIR / "android_automation.log"


def log(level: str, message: str):
    """One logger for the whole package: stderr (the client captures it on
    transport errors) + the log file (durable triage record — this is the
    file you grep when a session misbehaves)."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    line = f"[{ts}] [{level}] {message}"
    print(line, file=sys.stderr, flush=True)
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════════════
# Per-device session leases + FIFO wait queue
#
# Each MCP server process represents one AI session. Sessions run concurrently
# (one process per opencode session), so in-process state cannot coordinate them.
# A device lease is a filesystem lock keyed by serial: it grants a single session
# exclusive control of that device. Any other session wanting the same device
# registers a waiter token and joins a FIFO queue. Leases heartbeat on every tool
# call and auto-reclaim after DEVICE_LEASE_TTL of inactivity (crashes don't block).
#
# Files, all under config.DEVICE_LEASES_DIR:
#   <serial>.lock   — JSON {pid, serial, timestamp} held by the lease owner
#   <serial>.queue/ — waiter token files, FIFO by filename timestamp
# ══════════════════════════════════════════════════════════════════════════════


def _serial_to_filename(serial: str) -> str:
    """Sanitize a serial (USB id or IP:port) into a safe filename."""
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", serial)


def _lease_path(serial: str) -> Path:
    return config.DEVICE_LEASES_DIR / (_serial_to_filename(serial) + ".lock")


def _queue_dir(serial: str) -> Path:
    return config.DEVICE_LEASES_DIR / (_serial_to_filename(serial) + ".queue")


def _lease_holder(serial: str) -> dict | None:
    """Return {pid, idle_seconds} if a live, non-expired lease exists, else None.

    Liveness is decided by **timestamp freshness** (idle <= TTL) plus a
    same-host PID-alive check: the MCP runs on the host AND inside Docker
    containers, and PID namespaces differ, so a bare pid-alive check across
    namespaces would make a container-held lease look dead to a host waiter
    (and vice versa). Each lease records the holder's hostname; a waiter only
    trusts a PID-alive check when the holder is on the SAME host. Otherwise it
    falls back to TTL freshness alone. A lease whose holder is gone is treated
    as free and reclaimed immediately (no 5-minute wait after an MCP restart).
    """
    p = _lease_path(serial)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text())
    except Exception:
        return None
    pid = data.get("pid", 0)
    ts = data.get("timestamp", 0)
    idle = time.time() - ts
    if idle > config.DEVICE_LEASE_TTL:
        return None
    host = data.get("host", "")
    if host and host == _my_hostname() and not _pid_alive(pid):
        return None
    return {"pid": pid, "idle_seconds": int(idle)}


def _my_hostname() -> str:
    import socket
    return socket.gethostname()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by another user — treat as alive
    except OSError:
        return True  # conservative: assume alive if we can't tell


def _write_lease(serial: str):
    """Write the lease file with pid + hostname (atomic-ish via O_EXCL at create)."""
    import socket
    payload = json.dumps({
        "pid": os.getpid(),
        "serial": serial,
        "timestamp": time.time(),
        "host": socket.gethostname(),
    })
    config.DEVICE_LEASES_DIR.mkdir(parents=True, exist_ok=True)
    p = _lease_path(serial)
    tmp = p.with_suffix(".lock.tmp")
    tmp.write_text(payload)
    tmp.replace(p)


def _try_acquire(serial: str) -> bool:
    """Atomically create the lease file (O_CREAT|O_EXCL). Reclaims stale leases."""
    try:
        config.DEVICE_LEASES_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    p = _lease_path(serial)
    if p.exists() and _lease_holder(serial) is None:
        try:
            p.unlink()
        except OSError:
            pass
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({
                "pid": os.getpid(),
                "serial": serial,
                "timestamp": time.time(),
                "host": _my_hostname(),
            }))
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def _is_lease_ours(serial: str) -> bool:
    holder = _lease_holder(serial)
    return bool(holder and holder.get("pid") == os.getpid())


def _create_waiter_token(serial: str) -> str:
    qdir = _queue_dir(serial)
    qdir.mkdir(parents=True, exist_ok=True)
    token = f"{int(time.time() * 1000):016d}_{os.getpid()}"
    path = qdir / token
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"pid": os.getpid(), "serial": serial, "created": time.time()}))
    except FileExistsError:
        token = f"{token}_{time.time_ns()}"
        path.write_text(json.dumps({"pid": os.getpid(), "serial": serial, "created": time.time()}))
    return token


def _remove_waiter_token(serial: str, pid: int):
    qdir = _queue_dir(serial)
    if not qdir.exists():
        return
    for p in qdir.iterdir():
        if p.name.endswith(f"_{pid}"):
            try:
                p.unlink()
            except OSError:
                pass


def _cleanup_dead_tokens(serial: str):
    """Remove stale waiter tokens by age (namespace-safe).

    A waiter removes its own token on acquire or on timeout (max wait
    DEVICE_QUEUE_WAIT_SECONDS), so any token older than
    DEVICE_QUEUE_TOKEN_MAX_AGE is from a crashed/abandoned session. We cannot
    check token-owner PIDs — host and container PID namespaces differ.
    """
    qdir = _queue_dir(serial)
    if not qdir.exists():
        return
    cutoff = time.time() - config.DEVICE_QUEUE_TOKEN_MAX_AGE
    for p in qdir.iterdir():
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text())
            if data.get("created", 0) < cutoff:
                p.unlink()
        except Exception:
            try:
                p.unlink()
            except OSError:
                pass


def _queue_position(serial: str, pid: int) -> int | None:
    qdir = _queue_dir(serial)
    if not qdir.exists():
        return None
    tokens = sorted(p.name for p in qdir.iterdir() if p.is_file())
    for i, name in enumerate(tokens):
        if name.endswith(f"_{pid}"):
            return i + 1
    return None


def _queue_length(serial: str) -> int:
    qdir = _queue_dir(serial)
    if not qdir.exists():
        return 0
    return len([p for p in qdir.iterdir() if p.is_file()])


def touch_lease(serial: str):
    """Heartbeat our lease so it doesn't expire mid-session."""
    if not _is_lease_ours(serial):
        return
    try:
        _write_lease(serial)
    except Exception:
        pass


@contextmanager
def run_lease_scope():
    """Release the device leases a flow run acquires, however the run ends.

    Only a lease this run newly acquired is released. A lease the session
    already held before the run (a heartbeat, not an acquisition) is never
    recorded here, so it stays held for the session's interactive calls.

    Re-entrant: a scope opened inside another one (the dispatcher wraps a
    run_flow call, and the handler opens its own) records into the outermost
    list, and only the outermost scope releases.
    """
    outer = _scope_acquired.get()
    if outer is not None:
        yield
        return
    acquired: list[str] = []
    token = _scope_acquired.set(acquired)
    try:
        yield
    finally:
        _scope_acquired.reset(token)
        for serial in acquired:
            release_lease(serial)


def _note_acquired(serial: str) -> None:
    acquired = _scope_acquired.get()
    if acquired is not None and serial not in acquired:
        acquired.append(serial)


def release_lease(serial: str, unconditionally: bool = False):
    """Release our lease on a device so queued sessions can acquire it."""
    # Before the lock goes: the next holder must not find our UI server (#36).
    # The module is only loaded when the server backend is in use.
    ui_server = sys.modules.get(f"{__package__}.ui_server")
    if ui_server is not None:
        ui_server.stop(serial)
    p = _lease_path(serial)
    try:
        if p.exists():
            data = json.loads(p.read_text())
            if unconditionally or data.get("pid") == os.getpid():
                p.unlink()
                _held_serials.discard(serial)
    except Exception:
        pass
    _remove_waiter_token(serial, os.getpid())


def lease_status(serial: str) -> dict:
    holder = _lease_holder(serial)
    pid = os.getpid()
    return {
        "serial": serial,
        "leased": holder is not None,
        "holder_pid": holder.get("pid") if holder else None,
        "holder_idle_seconds": holder.get("idle_seconds") if holder else None,
        "ttl_seconds": config.DEVICE_LEASE_TTL,
        "is_ours": bool(holder and holder.get("pid") == pid),
        "queue_position": _queue_position(serial, pid),
        "queue_length": _queue_length(serial),
    }


def acquire_lease(serial: str, wait: bool = True, timeout: int | None = None) -> dict:
    """Acquire the per-device lease, joining a FIFO queue if the device is busy.

    - If we already hold it: heartbeat and return immediately.
    - If free: take it atomically.
    - If busy and wait: block up to `timeout` (default DEVICE_QUEUE_WAIT_SECONDS),
      then return the queue position so the caller/AI can retry or pick another
      device.
    - If busy and not wait: return the queue position immediately.

    Returns a dict with keys: acquired, status, serial, queue_position,
    holder_pid, holder_idle_seconds, method, waited_seconds.
    """
    pid = os.getpid()
    timeout = config.DEVICE_QUEUE_WAIT_SECONDS if timeout is None else timeout

    if _is_lease_ours(serial):
        touch_lease(serial)
        _held_serials.add(serial)
        return {"acquired": True, "status": "held", "serial": serial,
                "method": "heartbeat", "queue_position": None,
                "holder_pid": None, "holder_idle_seconds": None,
                "waited_seconds": 0.0}

    _cleanup_dead_tokens(serial)

    if _try_acquire(serial):
        _held_serials.add(serial)
        _note_acquired(serial)
        return {"acquired": True, "status": "acquired", "serial": serial,
                "method": "immediate", "queue_position": None,
                "holder_pid": None, "holder_idle_seconds": None,
                "waited_seconds": 0.0}

    if not wait:
        holder = _lease_holder(serial)
        return {"acquired": False, "status": "busy", "serial": serial,
                "queue_position": _queue_position(serial, pid),
                "holder_pid": holder.get("pid") if holder else None,
                "holder_idle_seconds": holder.get("idle_seconds") if holder else None,
                "waited_seconds": 0.0}

    _create_waiter_token(serial)
    deadline = time.time() + timeout
    while time.time() < deadline:
        _cleanup_dead_tokens(serial)
        pos = _queue_position(serial, pid)
        if pos == 1 and _try_acquire(serial):
            _remove_waiter_token(serial, pid)
            _held_serials.add(serial)
            _note_acquired(serial)
            return {"acquired": True, "status": "acquired", "serial": serial,
                    "method": "queued", "queue_position": None,
                    "holder_pid": None, "holder_idle_seconds": None,
                    "waited_seconds": round(timeout - max(0.0, deadline - time.time()), 1)}
        time.sleep(config.DEVICE_QUEUE_POLL_INTERVAL)

    _remove_waiter_token(serial, pid)
    holder = _lease_holder(serial)
    return {"acquired": False, "status": "busy", "serial": serial,
            "queue_position": _queue_position(serial, pid),
            "holder_pid": holder.get("pid") if holder else None,
            "holder_idle_seconds": holder.get("idle_seconds") if holder else None,
            "waited_seconds": round(timeout, 1)}


class DeviceBusyError(RuntimeError):
    """Raised when a tool targets a device whose lease we could not acquire."""

    def __init__(self, serial: str, lease: dict):
        self.serial = serial
        self.lease = lease
        self.queue_position = lease.get("queue_position")
        self.holder_pid = lease.get("holder_pid")
        self.holder_idle_seconds = lease.get("holder_idle_seconds")
        parts = [f"Device {serial} is busy: held by session PID {lease.get('holder_pid')}"
                 f" (idle {lease.get('holder_idle_seconds')}s)"]
        if lease.get("queue_position") is not None:
            parts.append(f"you are queue position {lease.get('queue_position')}")
        parts.append("Retry later, or select a different device with select_device.")
        super().__init__("; ".join(parts))

    def to_dict(self) -> dict:
        return {
            "status": "busy",
            "serial": self.serial,
            "queue_position": self.queue_position,
            "holder_pid": self.holder_pid,
            "holder_idle_seconds": self.holder_idle_seconds,
        }


def get_client() -> adbutils.AdbClient:
    global adb_client
    if adb_client is None:
        adb_client = adbutils.AdbClient(host=config.ADB_HOST, port=config.ADB_PORT)
    return adb_client


def wait_for_device(client: adbutils.AdbClient, serial: str, timeout: int = 120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            for d in client.device_list():
                if d.serial == serial:
                    completed = d.shell("getprop sys.boot_completed", timeout=5).strip()
                    if completed == "1":
                        time.sleep(2)
                        return
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError(f"Timed out after {timeout}s waiting for device {serial} to boot")


def _api_request(method: str, path: str, timeout: int = 180) -> dict:
    url = f"{config.EMULATOR_API_URL}{path}"
    try:
        req = urllib.request.Request(url, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Cannot reach emulator API at {config.EMULATOR_API_URL}: {exc.reason}. "
            "Check EMULATOR_API_URL, or unset it to use the local Android SDK emulator."
        )
    except (TimeoutError, OSError) as exc:  # socket timeout while reading the response
        raise RuntimeError(f"Emulator API at {config.EMULATOR_API_URL} did not answer in {timeout}s: {exc}")
    except json.JSONDecodeError:
        raise RuntimeError(f"Invalid JSON from emulator API at {url}")


def api_list() -> list[dict]:
    return _api_request("GET", "/list", timeout=10)


def api_start(session: str, timeout: float | None = None) -> dict:
    from urllib.parse import quote
    if timeout is None:
        timeout = min(config.BOOT_TIMEOUT, config.START_DEADLINE)
    return _api_request("POST", f"/start?session={quote(session)}", timeout=max(1, timeout))


def api_stop(session: str) -> dict:
    from urllib.parse import quote
    return _api_request("POST", f"/stop?session={quote(session)}", timeout=30)


def api_snapshot_save(session: str, snapshot_name: str) -> dict:
    from urllib.parse import quote
    path = f"/snapshot/save?session={quote(session)}&snapshot={quote(snapshot_name)}"
    return _api_request("POST", path, timeout=60)


def api_snapshot_load(session: str, snapshot_name: str) -> dict:
    from urllib.parse import quote
    path = f"/snapshot/load?session={quote(session)}&snapshot={quote(snapshot_name)}"
    return _api_request("POST", path, timeout=60)


def list_all_devices() -> list[dict]:
    """Query ADB for ALL devices (including unauthorized/offline) with type and model info.

    Returns a list of dicts with keys: serial, state, type, model, product, transport_id.
    Uses client.list(extended=True) to get full device info from 'adb devices -l'.
    """
    client = get_client()
    try:
        infos = client.list(extended=True)
    except Exception:
        infos = []

    result = []
    for info in infos:
        entry = {
            "serial": info.serial,
            "state": info.state,
            "type": ("emulator" if info.serial.startswith("emulator-")
                      else "wifi" if _is_tcp_serial(info.serial)
                      else "usb"),
            "model": info.tags.get("model", ""),
            "product": info.tags.get("product", ""),
            "transport_id": info.tags.get("transport_id", ""),
        }
        result.append(entry)
    return result


def _mdns_adb_ports(ip: str) -> list[int]:
    """Return wireless-debugging ports advertised via mDNS for *ip*.

    Android 11+ advertises `_adb-tls-connect._tcp` on mDNS with the device's
    current wireless-debugging port — the *intended* discovery mechanism.
    Runs `adb mdns services` (client command) and parses entries for *ip*.
    Returns [] if mDNS is unavailable or not advertising on this network.
    """
    import shutil
    import subprocess

    adb_bin = shutil.which("adb")
    if not adb_bin:
        return []
    try:
        out = subprocess.run(
            [adb_bin, "mdns", "services"], capture_output=True, text=True, timeout=8,
        ).stdout
    except Exception:
        return []
    ports: list[int] = []
    for line in out.splitlines():
        if "adb-tls-connect" not in line:
            continue
        # format: <flags> <index> <service-name> adb-tls-connect _adb-tls-connect._tcp local <ip:port>
        m = re.search(r"([0-9.]+):(\d+)\s*$", line.strip())
        if m and m.group(1) == ip:
            ports.append(int(m.group(2)))
    return sorted(set(ports))


def discover_wireless_adb(ip: str, port_range: tuple[int, int] = (32768, 61000),
                          timeout_per_port: float = 0.10, max_workers: int = 400,
                          connect: bool = True, try_mdns: bool = True) -> dict:
    """Find and connect to an Android device's wireless debugging port.

    Android 11+ wireless debugging assigns a RANDOM high port each time it is
    toggled (or the device reboots), so a hardcoded `ip:port` goes stale. The
    correct discovery mechanism is mDNS (`_adb-tls-connect._tcp`), tried first
    when *try_mdns* is set. If mDNS isn't advertising (common on locked-down
    networks), it falls back to scanning *ip* across the OS ephemeral range
    (default 32768-61000), tries `adb connect` on each open port, and returns
    the first that comes up as a real ADB device (not just an open socket).

    Returns:
        {"status": "connected"|"not_found"|"error", "serial", "host",
         "open_ports", "tried", "detail", "elapsed_s"}
    """
    import concurrent.futures as futures

    start = time.time()
    tried: list[str] = []

    def _try_connect_port(port: int) -> dict | None:
        serial = f"{ip}:{port}"
        try:
            get_client().connect(serial)
        except Exception:
            return None
        time.sleep(0.8)
        known = {d["serial"]: d for d in list_all_devices()}
        entry = known.get(serial)
        if entry and entry["state"] in ("device", "unauthorized", "offline"):
            return {
                "status": "connected", "serial": serial, "host": ip,
                "port": port, "state": entry["state"],
                "detail": f"Connected to {serial} (state={entry['state']})",
                "elapsed_s": round(time.time() - start, 2),
            }
        return None

    # ── Path 1: mDNS discovery (the intended mechanism) ──
    if try_mdns:
        mdns_ports = _mdns_adb_ports(ip)
        for port in mdns_ports:
            tried.append(f"{ip}:{port}")
            result = _try_connect_port(port)
            if result:
                result["method"] = "mdns"
                result["tried"] = tried
                return result
        # still fall through to scan if mDNS advertised nothing usable

    # ── Path 2: port scan over the ephemeral range ──
    def _probe(port: int) -> int | None:
        s = socket.socket()
        s.settimeout(timeout_per_port)
        try:
            s.connect((ip, port))
            return port
        except Exception:
            return None
        finally:
            s.close()

    open_ports: list[int] = []
    lo, hi = port_range
    with futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        for p in ex.map(_probe, range(lo, hi)):
            if p is not None:
                open_ports.append(p)

    open_ports.sort()
    if not open_ports:
        return {
            "status": "not_found", "host": ip, "open_ports": [],
            "detail": f"No open ports in {lo}-{hi} on {ip} — is wireless debugging enabled?",
            "elapsed_s": round(time.time() - start, 2),
            "tried": tried,
        }

    for port in open_ports:
        tried.append(f"{ip}:{port}")
        result = _try_connect_port(port)
        if result:
            result["method"] = "port_scan"
            result["open_ports"] = open_ports
            result["tried"] = tried
            return result

    return {
        "status": "not_found", "host": ip, "open_ports": open_ports,
        "tried": tried,
        "detail": "Open sockets found but none became an ADB device "
                  "(unauthorized? wrong ports? pair required?)",
        "elapsed_s": round(time.time() - start, 2),
    }


# Seconds a missing device may take to reappear before the call fails (#49).
RECONNECT_GRACE_SECONDS = 5


def auto_detect_serial() -> str:
    """The single online device, for callers with no serial and no default (#49).

    Exactly one online device -> its serial. Zero or several -> RuntimeError that
    says so and lists what ADB sees (never guesses between devices).
    """
    devices = list_all_devices()
    online = [d["serial"] for d in devices if d["state"] == "device"]
    if len(online) == 1:
        return online[0]
    seen = ", ".join(f"{d['serial']} ({d['state']})" for d in devices) or "nothing"
    if not online:
        raise RuntimeError(
            "No online Android devices found. Connect a device via USB, run "
            "'adb connect <ip>:<port>' for WiFi, or start an emulator with "
            f"start_emulator, then retry. ADB sees: {seen}."
        )
    raise RuntimeError(
        f"{len(online)} online devices ({', '.join(online)}); cannot choose "
        "one automatically. Pass serial='<adb serial>' on the call, or call "
        f"select_device from a session-aware client. ADB sees: {seen}."
    )


def resolve_serial() -> str:
    # ANDROID_SERIAL follows the standard Android convention (adb -s <serial>).
    # Falls back to EMULATOR_SERIAL for backward compatibility.
    env_serial = os.environ.get("ANDROID_SERIAL", "") or os.environ.get("EMULATOR_SERIAL", "")
    if env_serial:
        return env_serial

    client = get_client()
    try:
        devices = client.device_list()
    except Exception:
        devices = []

    usb_devices = []
    emulator_devices = []
    unauthorized_usb = []

    # Also check list() for unauthorized devices adbutils' device_list() filters out
    try:
        all_infos = client.list(extended=True)
        for info in all_infos:
            if info.state == "unauthorized" and not info.serial.startswith("emulator-"):
                unauthorized_usb.append(info.serial)
    except Exception:
        pass

    for d in devices:
        if d.get_state() != "device":
            continue
        if d.serial.startswith("emulator-"):
            emulator_devices.append(d.serial)
        else:
            usb_devices.append(d.serial)

    if unauthorized_usb:
        log("WARNING", f"Unauthorized USB device(s) found: {unauthorized_usb}. "
             f"Check the device screen and accept the USB debugging prompt.")

    if usb_devices:
        if len(usb_devices) > 1:
            log("INFO", f"Multiple USB devices: {usb_devices}, using {usb_devices[0]}. "
                 "Call list_devices/select_device to choose explicitly.")
        return usb_devices[0]
    if emulator_devices:
        return emulator_devices[0]
    # No devices at all — return empty so the caller fails loudly with guidance
    # instead of silently cold-starting an emulator.
    log("WARNING", "No online devices found in ADB. "
        "Connect USB/WiFi, or start an emulator explicitly with start_emulator.")
    return ""


def ensure_device(serial: str, set_default: bool = True) -> adbutils.AdbDevice:
    """Get or reconnect to the target device. Routes to USB or emulator path.

    `set_default=False` (per-call routing): connecting must NOT mutate the
    process-wide default that other sessions sharing this MCP process target
    (#29). Only default-path resolution (get_device without a route,
    select_device) passes True.
    """
    resolved_serial = serial or resolve_serial()
    if not resolved_serial:
        raise RuntimeError(
            "No Android devices found. Connect a device via USB, run "
            "'adb connect <ip>:<port>' for WiFi, or start an emulator with "
            "start_emulator, then retry. Use list_devices to see what ADB sees."
        )
    # Only an explicit serial may be persisted. An auto-detected one (empty
    # `serial`, resolved above) is never written: every bare call re-detects.
    if set_default and serial:
        # Update both config values so existing EMULATOR_SERIAL references keep working
        config.EMULATOR_SERIAL = resolved_serial
        config.DEVICE_SERIAL = resolved_serial

    is_emulator = resolved_serial.startswith("emulator-")
    _device_types[resolved_serial] = "emulator" if is_emulator else "usb"

    if is_emulator:
        return _ensure_emulator(resolved_serial)
    return _ensure_usb_device(resolved_serial)


def _is_tcp_serial(serial: str) -> bool:
    """True if the serial is an IP:port (WiFi ADB), not USB or emulator."""
    return bool(re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d+$", serial))


# ── Per-tool-call device reads (#35) ────────────────────────────────────────
# One tool call asks for the device many times. Inside a `call_scope` the
# liveness check and the viewport are remembered per serial; outside one
# nothing is. The scope is a ContextVar, so calls never share it, and flow step
# threads that copy the context see the call's own.
LIVENESS_RECHECK_S = 10.0  # long calls (flows, waits) ping again after this
_call_cache: ContextVar[dict | None] = ContextVar("aa_call_cache", default=None)

# Shell commands that cannot change the viewport. Anything else drops it.
_READ_ONLY_CMD = re.compile(
    r"(echo alive|dumpsys [^;&|\n]*|wm (size|density)|settings get [^;&|\n]*)$")


def begin_call_cache():
    """Start remembering device reads for one tool call; returns the token."""
    return _call_cache.set({})


def end_call_cache(token) -> None:
    _call_cache.reset(token)


@contextmanager
def call_scope():
    token = begin_call_cache()
    try:
        yield
    finally:
        end_call_cache(token)


def call_cache_get(kind: str, serial: str, max_age: float):
    """The value remembered in this call, if younger than `max_age` seconds."""
    entry = (_call_cache.get() or {}).get((kind, serial))
    if entry is None or time.monotonic() - entry[0] >= max_age:
        return None
    return entry[1]


def call_cache_put(kind: str, serial: str, value) -> None:
    cache = _call_cache.get()
    if cache is not None:
        cache[(kind, serial)] = (time.monotonic(), value)


def _forget(serial: str | None = None, kind: str | None = None) -> None:
    cache = _call_cache.get()
    if cache:
        for key in [k for k in cache
                    if (serial is None or k[1] == serial) and (kind is None or k[0] == kind)]:
            del cache[key]


def _watch(serial: str, device):
    """Make `device.shell` drop what a failure or a command makes doubtful."""
    shell = getattr(device, "shell", None)
    if shell is None or getattr(device, "_aa_watched", False) is True:
        return device

    def watched(cmd, *args, **kwargs):
        if not _READ_ONLY_CMD.match(str(cmd)):
            _forget(serial, "viewport")
        try:
            return shell(cmd, *args, **kwargs)
        except Exception:
            _forget(serial)  # the next get_device() checks the device again
            raise
        finally:
            if config.UI_BACKEND == "server":  # its reads wait out an input (#36)
                from . import ui_server
                ui_server.note_input(serial, cmd)

    device.shell = watched
    device._aa_watched = True
    return device


def _cached_alive(serial: str) -> adbutils.AdbDevice | None:
    """Return the cached handle for `serial` if it still answers, else drop it.

    Asked once per tool call (and again after LIVENESS_RECHECK_S or a failed
    shell command).
    """
    d = _device_cache.get(serial)
    if d is not None:
        if call_cache_get("alive", serial, LIVENESS_RECHECK_S) is d:
            return d
        try:
            if d.shell("echo alive", timeout=3).strip():
                call_cache_put("alive", serial, d)
                return d
        except Exception:
            pass
    _device_cache.pop(serial, None)
    _forget(serial)
    return None


def _ensure_usb_device(serial: str) -> adbutils.AdbDevice:
    """USB / WiFi device connection: simple, no lock, no cold-start."""

    d = _cached_alive(serial)
    if d is not None:
        return d

    client = get_client()

    # Find device in ADB list
    for d in client.device_list():
        if d.serial == serial:
            _device_cache[serial] = d
            return d

    # For WiFi (TCP) devices: auto-connect if not in the list
    if _is_tcp_serial(serial):
        log("INFO", f"WiFi device {serial} not in ADB list — attempting adb connect...")
        try:
            client.connect(serial)
            time.sleep(1)
            for d in client.device_list():
                if d.serial == serial:
                    _device_cache[serial] = d
                    log("INFO", f"WiFi device {serial} connected")
                    return d
        except Exception as exc:
            log("WARNING", f"adb connect {serial} failed: {exc}")

    # Brief reconnection grace for USB / WiFi devices, then fail fast.
    d = _wait_in_adb_list(client, serial)
    if d is not None:
        return d

    raise DeviceUnreachable(
        f"Device {serial} is not online. "
        "Check that the device is unlocked, USB/WiFi debugging is authorized, "
        "and the cable/WiFi is connected."
    )


def _wait_in_adb_list(client, serial: str):
    """Poll ADB for `serial` until RECONNECT_GRACE_SECONDS passes (a blip, not a boot).

    Checks about once per second and returns as soon as the device is listed.
    Returns None only after the deadline; the loop is bounded by that deadline.
    """
    start = time.monotonic()
    deadline = start + RECONNECT_GRACE_SECONDS
    while True:
        for d in client.device_list():
            if d.serial == serial:
                _device_cache[serial] = d
                log("INFO", f"Device {serial} reconnected after "
                     f"{round(time.monotonic() - start, 1)}s")
                return d
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(1.0, remaining))


def _ensure_emulator(serial: str) -> adbutils.AdbDevice:
    """Emulator connection. NEVER cold-starts an emulator (#49).

    A vanished emulator is a lost device: after a short reconnect grace it raises
    DeviceUnreachable so a flow step fails in seconds. Booting an emulator is an
    explicit tool call (start_emulator / emulator), never a side effect of
    connecting.
    """

    d = _cached_alive(serial)
    if d is not None:
        return d

    client = get_client()

    for d in client.device_list():
        if d.serial == serial:
            _device_cache[serial] = d
            return d

    d = _wait_in_adb_list(client, serial)
    if d is not None:
        return d

    raise DeviceUnreachable(
        f"Emulator {serial} is not online and was not started automatically. "
        "Start it explicitly with start_emulator (or the emulator tool), "
        "or use list_devices to see what ADB sees."
    )


# ══════════════════════════════════════════════════════════════════════════════
# Device targeting: per-call route (#29) + per-session selection (#31)
#
# MCP tool calls carry no caller identity, and one OpenCode directory shares a
# single MCP process across its sessions — so the pin must come from the call
# itself. The dispatcher sets _route_serial from the call's optional `serial`
# argument; every get_device() in that call's execution — handler, nested
# flow/test steps, auto-wake — resolves through it. Calls without `serial`
# resolve against the CALLING SESSION's own select_device selection (via
# session_scope), never another session's; the order of last resort is the
# operator's process default (ANDROID_SERIAL / auto-detect). A pinned process
# (ANDROID_AUTOMATION_PIN_DEVICE) accepts only its pin, whatever the call says.
# ══════════════════════════════════════════════════════════════════════════════

_route_serial: ContextVar[Optional[str]] = ContextVar("aa_route_serial", default=None)


def set_route_serial(serial: str | None):
    """Aim this call's execution at `serial` (None/"" = process default).

    Returns a token to pass to reset_route_serial when the call ends.
    """
    return _route_serial.set((serial or "").strip() or None)


def reset_route_serial(token) -> None:
    """Restore the route ContextVar after a call finishes."""
    try:
        _route_serial.reset(token)
    except Exception:
        _route_serial.set(None)


def route_serial() -> Optional[str]:
    """The serial this call is pinned to, if any (None = process default)."""
    return _route_serial.get()


class PinnedDeviceError(RuntimeError):
    """A call targeted a device this process is pinned away from."""

    def __init__(self, requested: str, pinned: str):
        self.requested = requested
        self.pinned = pinned
        super().__init__(
            f"This MCP server is pinned to '{pinned}' "
            f"(ANDROID_AUTOMATION_PIN_DEVICE), so it refuses to target '{requested}'. "
            "Concurrent sessions should each get their own pinned MCP instance: "
            f"register another server entry with ANDROID_SERIAL='{requested}' "
            "and ANDROID_AUTOMATION_PIN_DEVICE set, and call its tools instead."
        )


def _operator_default_serial() -> tuple[str, bool]:
    """The process default from environment or auto-detection.

    Returns (serial, auto_detected). auto_detected is True when the serial came
    from auto-detection rather than an env var or configured default; such a
    serial must not be persisted into config (#49).

    When at most one session is attached to this process, the mutable
    config.DEVICE_SERIAL (which select_device/auto-connect may have updated)
    is also a valid default. With multiple sessions, only operator configuration
    (ANDROID_SERIAL / EMULATOR_SERIAL from environment) or auto-detection is used
    to avoid one session's selection becoming another's default.
    """
    if session_scope.session_count() <= 1:
        # An unset/empty default (ANDROID_SERIAL="" included) falls through to
        # auto-detection of the single online device (#49).
        configured = config.DEVICE_SERIAL or config.EMULATOR_SERIAL
        if configured:
            return configured, False
        return auto_detect_serial(), True
    env_serial = os.environ.get("ANDROID_SERIAL", "") or os.environ.get("EMULATOR_SERIAL", "")
    if env_serial:
        return env_serial, False
    return resolve_serial(), True


def _resolve_target_with_source(explicit: str | None,
                                session_serial: str | None) -> tuple[str, bool]:
    """(serial, auto_detected). auto_detected is True only for the auto-detect default."""
    route = (explicit if explicit is not None else _route_serial.get()) or ""
    route = route.strip()
    if config.PINNED_SERIAL:
        if route and route != config.PINNED_SERIAL:
            raise PinnedDeviceError(route, config.PINNED_SERIAL)
        return config.PINNED_SERIAL, False
    if route:
        return route, False
    if session_serial:
        return session_serial, False
    serial, auto = _operator_default_serial()
    if not serial:
        raise RuntimeError(
            "No Android devices found. Connect a device via USB, run "
            "'adb connect <ip>:<port>' for WiFi, or start an emulator with "
            "start_emulator, then retry. Use list_devices to see what ADB sees."
        )
    return serial, auto


def _resolve_target(explicit: str | None, session_serial: str | None) -> str:
    return _resolve_target_with_source(explicit, session_serial)[0]


def resolve_target_serial(explicit: str | None = None) -> str:
    """Which device should THIS call drive?

    Precedence:
      1. Call's own `serial` argument (explicit per-call routing)
      2. Per-call route ContextVar (set by dispatcher from `serial` arg)
      3. Calling session's selection (ONLY if caller has a session ID in _meta)
      4. Operator default: ANDROID_SERIAL / EMULATOR_SERIAL env var → auto-detect

    A pinned process (ANDROID_AUTOMATION_PIN_DEVICE) resolves to its pin only.
    Unidentified callers (no session ID) MUST use serial= or set ANDROID_SERIAL.
    """
    route = explicit if explicit is not None else _route_serial.get()
    # A call that names its device needs no session selection.
    # Only use session selection if the caller has a session ID.
    session_serial = None if route else session_scope.selection()
    return _resolve_target(explicit, session_serial)


def active_serial() -> str:
    """Best-effort serial this caller's bare calls target (display/logging)."""
    return (
        route_serial()
        or session_scope.peek()
        or config.DEVICE_SERIAL
        or config.EMULATOR_SERIAL
        or ""
    )


class ImplicitDeviceRefusedError(RuntimeError):
    """An unidentified caller attempted a data-destructive operation without serial=."""

    def __init__(self, action: str):
        self.action = action
        super().__init__(
            f"Refusing '{action}' on an implicit device: this call carries no "
            "session ID and no serial= argument. Data-destructive operations "
            "require an explicit target. Fix: pass serial='<adb serial>' on this "
            "call (list_devices shows what is online), or set ANDROID_SERIAL "
            "environment variable, or use a client that sends a session ID "
            "and call select_device() first."
        )


def require_explicit_device(action: str) -> None:
    """Guard data-destructive operations against implicit device usage.

    Requires either:
      - A `serial` argument on the call (sets _route_serial)
      - A session ID in _meta with a prior select_device() call
      - ANDROID_AUTOMATION_PIN_DEVICE or ANDROID_SERIAL environment variable
    """
    if _route_serial.get():
        return  # Call provided explicit serial=
    if session_scope.current_key() is not None:
        if session_scope.selection():
            return  # Identified session with a selection
    # No route, no identified session with selection → refuse
    log("WARN", f"Refused implicit device for '{action}': no serial=, no session ID with selection")
    raise ImplicitDeviceRefusedError(action)


def device_type(serial: str) -> str:
    """'usb' / 'emulator' for a serial we have resolved this session."""
    return _device_types.get(serial, "unknown")


def reset_device_cache(serial: str | None = None) -> None:
    """Drop cached device handle(s) so the next call reconnects fresh."""
    if serial:
        _device_cache.pop(serial, None)
    else:
        _device_cache.clear()
    _forget(serial or None)


def get_device(serial: str | None = None) -> adbutils.AdbDevice:
    """Resolve the target device for THIS call, acquire its lease, connect.

    Precedence for the target: the call's own `serial` argument → the per-call
    route set by the dispatcher → the calling session's own selection (#31) →
    the operator default. A routed or session-selected resolution never
    mutates the process default, so concurrent sessions sharing this server
    process cannot steer each other's calls.

    Blocks up to DEVICE_QUEUE_WAIT_SECONDS if the device is leased by another
    session; if still busy, raises DeviceBusyError so the AI can retry or pick
    a different device. Never silently cold-starts an emulator.
    """
    # One lookup: resolve + know whether this call had its own target. A call
    # that names a device needs no session selection — and must not be refused
    # because an *unidentified* caller's default would otherwise be ambiguous.
    explicit = serial if serial is not None else _route_serial.get()
    session_serial = None if explicit else session_scope.selection()
    target, auto_detected = _resolve_target_with_source(serial, session_serial)
    routed = explicit is not None or session_serial is not None

    lease = acquire_lease(target, wait=True)
    if not lease.get("acquired"):
        raise DeviceBusyError(target, lease)

    try:
        # Only an explicit default-path choice may update the process default.
        # A routed call must not steer another session's device, and an
        # auto-detected device is never persisted (#49): bare calls re-detect.
        device = _watch(target, ensure_device(
            target, set_default=not (routed or auto_detected)))
    except Exception:
        # Don't hold the lease if we can't actually connect.
        release_lease(target)
        raise
    return device


def dismiss_system_dialogs(device: adbutils.AdbDevice | None = None):
    if device is None:
        try:
            device = get_device()
        except Exception:
            return
    cmds = [
        "am broadcast -a android.intent.action.CLOSE_SYSTEM_DIALOGS",
        "input keyevent 4",
        "am broadcast -a android.intent.action.BOOT_COMPLETED",
    ]
    for cmd in cmds:
        try:
            device.shell(cmd, timeout=config.SHELL_TIMEOUT_FAST)
            time.sleep(0.3)
        except Exception:
            pass


def disable_animations(device: adbutils.AdbDevice | None = None):
    if device is None:
        try:
            device = get_device()
        except Exception:
            return
    try:
        for ns, setting in [
            ("global", "window_animation_scale"),
            ("global", "transition_animation_scale"),
            ("global", "animator_duration_scale"),
        ]:
            device.shell(
                f"settings put {ns} {setting} 0",
                timeout=config.SHELL_TIMEOUT_FAST,
            )
        log("INFO", "Animations disabled")
    except Exception as exc:
        log("WARNING", f"Could not disable animations: {exc}")


def is_keyboard_visible(device: adbutils.AdbDevice | None = None) -> bool:
    """Check if the soft keyboard is currently shown.

    Uses WindowManager's INPUT_METHOD window visibility (via get_window_info).
    This is reliable on MIUI, where `dumpsys input_method` mVisibleBound can
    report false while the keyboard is clearly on screen.
    """
    if device is None:
        try:
            device = get_device()
        except Exception:
            return False
    try:
        from .window import get_window_info
        wi = get_window_info(device)
        return bool(wi.get("imeVisible"))
    except Exception:
        return False


def hide_keyboard(device: adbutils.AdbDevice | None = None) -> dict:
    """Dismiss the on-screen keyboard without changing IME settings.

    Dismissal strategy (verified on-device against a Compose app):
      1. KEYCODE_BACK — while a text field holds focus, the IME consumes the
         first BACK and only hides the keyboard; the app window (dialogs,
         activities) never receives it (live test confirmed the activity stays
         unchanged). This is the SAFE method: a Compose dialog with
         `dismissOnBackPress` or an activity's onBackPressed is NOT triggered,
         and — critically — Compose text fields do NOT drop focus on neutral
         taps, so BACK is the only reliable dismiss.
      2. If still visible after BACK, fall back to a gesture back swipe
         (left edge → rightward). This is the system back gesture on
         gesture-nav devices (Android 10+), so it CAN close dialogs / leave
         screens — never the primary method.
    No IME switching, no Gboard hacks — the device's keyboard is untouched.
    Returns {"hidden": <verified final state>, "method": <what worked>}.
    """
    if device is None:
        device = get_device()

    if not is_keyboard_visible(device):
        return {"hidden": True, "method": "already_hidden"}

    # 1. KEYCODE_BACK — safe: the focused IME swallows it and only hides.
    #    Poll instead of a fixed sleep: the IME hide animation can take
    #    ~0.4s, and a single too-early check would wrongly fall through to
    #    the gesture swipe (which closes dialogs). Give it up to ~1.5s.
    device.shell("input keyevent 4", timeout=config.SHELL_TIMEOUT_FAST)
    method = "back_key"
    for _ in range(8):
        if not is_keyboard_visible(device):
            return {"hidden": True, "method": method}
        time.sleep(0.2)

    try:
        height = int(device.shell("wm size", timeout=config.SHELL_TIMEOUT_FAST).strip().split(": ")[-1].split("x")[1])
    except Exception:
        height = 2340

    # 2. Verify; fall back to gesture back swipe only if BACK truly left the
    #    IME up (rare). This is the system back gesture on gesture-nav devices
    #    (Android 10+), so it CAN close dialogs / leave screens — the BACK key
    #    above is the safe path and must be given time to land first.
    mid_y = height // 2
    device.shell(
        f"input swipe 5 {mid_y} 300 {mid_y} 150",
        timeout=config.SHELL_TIMEOUT_FAST,
    )
    for _ in range(8):
        if not is_keyboard_visible(device):
            return {"hidden": True, "method": "back_key+gesture_back_swipe"}
        time.sleep(0.2)
    return {"hidden": False, "method": "back_key+gesture_back_swipe"}


# ---- Activity tracking ----


def quick_activity() -> str:
    """Return the topmost resumed activity, with layered detection.

    Layer 1: `dumpsys activity activities` mResumedActivity — fast, reliable on AOSP.
    Layer 2: `dumpsys window` mCurrentFocus — last match is the topmost window
             (some MIUI ROMs report multiple focus lines across displays).
    Layer 3: `dumpsys activity top` ACTIVITY line — most reliable on MIUI /
             single-activity Compose apps, and when the screen was dozing so
             layer 1 never resumed a new activity.
    """
    try:
        device = get_device()
    except Exception:
        return "no-device"

    # Layer 1: mResumedActivity
    try:
        result = device.shell(
            "dumpsys activity activities 2>/dev/null | grep -m1 mResumedActivity",
            timeout=2,
        )
        m = re.search(r"u0\s+(\S+)", result)
        if m:
            return m[1]
    except Exception:
        pass

    # Layer 2: mCurrentFocus (last match)
    try:
        result2 = device.shell(
            "dumpsys window 2>/dev/null | grep mCurrentFocus",
            timeout=2,
        )
        matches = re.findall(r"Window\{[^}]*\s+(\S+)\}", result2)
        if matches:
            return matches[-1]
    except Exception:
        pass

    # Layer 3: dumpsys activity top (last ACTIVITY line = topmost)
    try:
        result3 = device.shell(
            "dumpsys activity top 2>/dev/null | grep ACTIVITY",
            timeout=2,
        )
        matches = re.findall(r"ACTIVITY\s+(\S+)", result3)
        if matches:
            return matches[-1]
    except Exception:
        pass

    return "unknown"


_activity_cache: dict[str, tuple[str, float]] = {}


def cached_activity() -> str:
    """Last-known foreground activity for THIS call's target device (#29:
    the cache is per serial — two devices driven by one process must not
    read each other's activity; #31: the target may be this session's
    selection rather than the process default)."""
    key = route_serial() or session_scope.peek() or config.DEVICE_SERIAL \
        or config.EMULATOR_SERIAL or "default"
    now = time.monotonic()
    cached = _activity_cache.get(key)
    if cached and cached[0] and (now - cached[1]) < config.ACTIVITY_CACHE_TTL:
        return cached[0]
    activity = quick_activity()
    _activity_cache[key] = (activity, now)
    return activity


def forget_activity() -> None:
    """Drop the cached foreground activity, so the next read asks the device."""
    _activity_cache.clear()


_TASK_HEADER_RE = re.compile(r"Task\{")
_TASK_ID_RE = re.compile(r"\bt(\d+)\b")
_BASE_ACTIVITY_RE = re.compile(r"(?:baseActivity|realActivity)=(?:ComponentInfo\{)?([A-Za-z0-9_.]+)/")


def top_task_packages(dump: str) -> set[str]:
    """Packages of the base and real activities of the top resumed task.

    Read from `dumpsys activity activities`. The task that holds mResumedActivity
    is the top task. Its baseActivity / realActivity name the app the task was
    started for, even when the screen on top is another package's (Settings
    restored on its search screen, for example). Empty when the dump has no
    resumed task.
    """
    lines = dump.splitlines()
    resumed = next((i for i, line in enumerate(lines) if "mResumedActivity" in line), None)
    if resumed is None:
        return set()
    headers = [i for i, line in enumerate(lines) if _TASK_HEADER_RE.search(line)]
    task_id = _TASK_ID_RE.search(lines[resumed])
    start = None
    if task_id:
        wanted = re.compile(rf"Task\{{[^}}]*#{task_id.group(1)}\b")
        start = next((i for i in headers if wanted.search(lines[i])), None)
    if start is None:
        above = [i for i in headers if i <= resumed]
        start = above[-1] if above else next((i for i in headers if i > resumed), None)
    if start is None:
        return set()
    following = [i for i in headers if i > start]
    end = following[0] if following else len(lines)
    packages: set[str] = set()
    for line in lines[start:end]:
        packages.update(m.group(1) for m in _BASE_ACTIVITY_RE.finditer(line))
    return packages


def _top_task_packages() -> set[str]:
    try:
        dump = get_device().shell(
            "dumpsys activity activities 2>/dev/null", timeout=config.SHELL_TIMEOUT_DUMPSYS)
    except Exception:
        return set()
    return top_task_packages(dump or "")


def launch_and_supervise(component: str, package_hint: str = "", timeout: int = 15) -> dict:
    """Launch a component and block until its activity is confirmed foreground.

    - Wakes the device first (screen on + keyguard dismissed). Without this, `am
      start` spawns the process but the activity stays suspended on a dozing
      device, and no activity detector can see it.
    - Retries a swallowed `am start` once (first call can race the launcher).
    - Confirms via `quick_activity` (layered detector) until the package appears
      or the timeout expires.

    Returns {"status": "ok", "current_activity", ...} only when the app is really
    up, or a structured launch_failed/error.
    """
    ensure_screen_awake()
    device = get_device()

    start_out = ""
    for attempt in range(2):
        start_out = device.shell(f"am start -n {component}", timeout=config.SHELL_TIMEOUT_NORMAL)
        if "Error" in start_out or "Exception" in start_out:
            # Warn-but-continue cases: 'already running' / 'brought to the front'
            if "already running" in start_out.lower() or "brought to the front" in start_out.lower():
                break
            time.sleep(1)
            continue
        break
    else:
        return {"status": "error", "message": start_out.strip(), "component": component}

    time.sleep(1.5)
    last_activity = "unknown"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            last_activity = quick_activity()
        except Exception:
            last_activity = "error"
        # If we know the target package, we MUST see it in the activity
        if package_hint and package_hint in last_activity:
            return {"status": "ok", "current_activity": last_activity,
                    "component": component, "elapsed_s": round(timeout - max(0.0, deadline - time.time()), 1)}
        # The foreground screen can belong to another package while the app's own
        # task is up (Settings on a search screen of a separate package). The
        # top task's base activity settles it. Checked only on a miss, so the
        # usual path costs nothing extra.
        if package_hint and package_hint in _top_task_packages():
            return {"status": "ok", "current_activity": last_activity,
                    "component": component, "elapsed_s": round(timeout - max(0.0, deadline - time.time()), 1),
                    "note": f"foreground is another package; the top task's base activity belongs to {package_hint}"}
        time.sleep(1)

    # Without a package hint, accept any reasonable activity after waiting long enough
    if not package_hint and last_activity not in ("Launcher", "no-device", "unknown", "error"):
        return {"status": "ok", "current_activity": last_activity,
                "component": component, "note": "unconfirmed"}

    # If we had a package hint and never saw it, the launch failed
    return {"status": "launch_failed", "current_activity": last_activity,
            "expected": package_hint, "component": component}


def digit_to_keycode(digit: str) -> int:
    return config.DIGIT_KEYCODES.get(digit, 0)


def normalize_ascii_text(text: str) -> tuple[str, dict]:
    """Reduce arbitrary text to what `adb shell input text` can type.

    `input text` crashes with a NullPointerException on non-ASCII input
    (verified on MI 6X / Android 13). This strips accents via NFKD
    decomposition and removes characters with no ASCII equivalent, returning
    (safe_text, info) where info documents what changed.

    - ``info["changed"]``   True if any character was altered
    - ``info["removed"]``   list of characters that had no ASCII equivalent
    - ``info["notes"]``     human-readable summary of the transformations
    """
    import unicodedata

    if not text:
        return text, {"changed": False, "removed": [], "notes": []}

    removed: list[str] = []
    out: list[str] = []
    for ch in text:
        if ord(ch) < 128:
            out.append(ch)
            continue
        # Try accent decomposition: "é" → "e" + combining accent
        decomposed = unicodedata.normalize("NFKD", ch)
        ascii_part = "".join(c for c in decomposed if ord(c) < 128)
        if ascii_part:
            out.append(ascii_part)
        else:
            removed.append(ch)

    safe = "".join(out)
    notes = []
    if removed:
        notes.append(f"removed non-ASCII char(s) without ASCII equivalent: {removed!r}")
    if safe != text:
        notes.append(f"normalized to ASCII: {text!r} → {safe!r}")
    return safe, {"changed": safe != text, "removed": removed, "notes": notes}


# Keycodes per `input keyevent` command when deleting a field's text.
DELETE_CHUNK = 50


def _delete_chars(device, count: int) -> None:
    for start in range(0, count, DELETE_CHUNK):
        keys = " ".join(["67"] * min(DELETE_CHUNK, count - start))
        device.shell(f"input keyevent {keys}", timeout=config.SHELL_TIMEOUT_NORMAL)


def clear_focused_edittext(device: adbutils.AdbDevice | None = None, use_move_end: bool = True,
                           xml: str | None = None, bounds: str | None = None,
                           verify: bool = True, current: str | None = None) -> str | None:
    """Clear the currently focused EditText field.

    Handles the case where the cursor does NOT land at the end when the field
    receives focus (some apps place it one character left). After deleting the
    expected character count, it re-reads the field and deletes any residue
    until it is empty.

    ``xml`` and ``bounds`` (optional) let the caller pass a tree taken before
    the field was focused: the EditText at ``bounds`` is read from that tree,
    which saves a dump. If it is not there, the tree is dumped as before.
    ``current`` is the field's text when the caller has just read it.

    ``verify=False`` skips the re-read; the caller must then check for residue
    itself (``text_entry.enter_text(cleared_unverified=True)``). A password
    field is always re-read, since its content cannot be checked later.

    Returns the cleared text, or None if no focused EditText was found.
    """
    if device is None:
        device = get_device()
    from .view_tree import get_view_xml
    import xml.etree.ElementTree as ET

    def _field(node) -> tuple[str, bool]:
        return node.get("text", ""), node.get("password", "") == "true"

    def _focused_field() -> tuple[str, bool]:
        root = ET.fromstring(get_view_xml())
        for el in root.iter():
            if el.get("focused", "") == "true" and el.get("class", "").endswith("EditText"):
                return _field(el)
        return "", False

    def _field_at_bounds(tree: str) -> tuple[str, bool] | None:
        want = (bounds or "").replace(" ", "")
        try:
            nodes = ET.fromstring(tree).iter()
        except ET.ParseError:
            return None
        for el in nodes:
            if (el.get("class", "") or "").endswith("EditText") \
                    and el.get("bounds", "").replace(" ", "") == want:
                return _field(el)
        return None

    deleting = None
    try:
        is_password = False
        if current is None:
            found = None
            if xml is not None and bounds:
                found = _field_at_bounds(xml)
            if found is None:
                found = _focused_field()
            current, is_password = found
        if not current:
            return current or None
        deleting = current
        if use_move_end:
            device.shell("input keyevent 123", timeout=config.SHELL_TIMEOUT_FAST)
            time.sleep(0.1)
        # Delete one char more than the reported length to cover the
        # cursor-jump-left case, then verify and top up as needed.
        _delete_chars(device, len(current) + 1)
        time.sleep(0.2)
        if not (verify or is_password):
            return current
        # Verification loop — re-read the field and delete any residue.
        for _ in range(3):
            residue, _pw = _focused_field()
            if not residue:
                break
            _delete_chars(device, len(residue) + 1)
            time.sleep(0.2)
        return current
    except Exception:
        pass
    # An unverified clear that failed part way still has to be checked.
    return None if verify else deleting


# ══════════════════════════════════════════════════════════════════════════════
# USB Device Power Management
# ══════════════════════════════════════════════════════════════════════════════


def is_screen_on(device: adbutils.AdbDevice | None = None) -> bool:
    """Check if the device screen is currently on/awake."""
    if device is None:
        try:
            device = get_device()
        except Exception:
            return True  # Assume on if we can't check
    try:
        output = device.shell(
            "dumpsys power 2>/dev/null | grep -m1 'mWakefulness='",
            timeout=config.SHELL_TIMEOUT_FAST,
        ).strip()
        return "Awake" in output
    except Exception:
        return True


def _get_screen_size(device: adbutils.AdbDevice) -> tuple[int, int]:
    """Get device screen dimensions. Falls back to 1080x2340 (OnePlus 7 Pro)."""
    try:
        size_str = device.shell("wm size", timeout=config.SHELL_TIMEOUT_FAST).strip()
        size = size_str.split(": ")[-1]
        w_str, h_str = size.split("x")
        return int(w_str), int(h_str)
    except Exception:
        return 1080, 2340


def _swipe_up_to_unlock(device: adbutils.AdbDevice):
    """Swipe from bottom to middle to dismiss the lock screen (no-password device)."""
    width, height = _get_screen_size(device)
    start_y = int(height * config.SWIPE_UNLOCK_START_FRACTION)
    end_y = int(height * config.SWIPE_UNLOCK_END_FRACTION)
    mid_x = width // 2
    device.shell(
        f"input swipe {mid_x} {start_y} {mid_x} {end_y} {config.SWIPE_WAKE_DURATION_MS}",
        timeout=config.SHELL_TIMEOUT_FAST,
    )
    time.sleep(0.5)


def ensure_screen_awake(device: adbutils.AdbDevice | None = None) -> dict:
    """Auto-wake the device if screen is off. Transparent — returns fast if already awake.

    Call this before any screen-dependent tool (screenshot, get_ui_tree, tap, etc.).
    If the screen is already on, returns immediately (no-op, ~5ms).
    Only wakes + unlocks if the device is in Doze/Sleep mode.
    """
    if device is None:
        try:
            device = get_device()
        except Exception:
            return {"woken": False, "method": "no_device"}

    if is_screen_on(device):
        return {"woken": False, "method": "already_awake"}

    log("INFO", "Screen off — auto-waking...")
    return wake_device(device)


def wake_device(device: adbutils.AdbDevice | None = None) -> dict:
    """Wake the device from sleep and dismiss the lock screen.

    Sequence: POWER key to wake screen, then wm dismiss-keyguard to
    dismiss the lock screen. Works reliably on devices with no password/PIN.
    Safe to call even if already awake (no-op).
    """
    if device is None:
        device = get_device()

    if is_screen_on(device):
        return {"woken": True, "method": "already_awake", "steps": []}

    # POWER key to wake the screen
    device.shell("input keyevent 26", timeout=config.SHELL_TIMEOUT_FAST)
    time.sleep(0.5)
    steps = ["power_key"]

    # Dismiss lock screen / keyguard
    device.shell("wm dismiss-keyguard", timeout=config.SHELL_TIMEOUT_FAST)
    time.sleep(0.3)
    steps.append("dismiss_keyguard")

    # Close any lingering notification shade or system overlay
    device.shell("input keyevent 3", timeout=config.SHELL_TIMEOUT_FAST)
    time.sleep(0.2)
    steps.append("home_key")

    return {"woken": True, "method": "power+dismiss_keyguard+home", "steps": steps}


def sleep_device(device: adbutils.AdbDevice | None = None) -> dict:
    """Put the device screen to sleep via SLEEP key (keyevent 223).

    Uses KEYCODE_SLEEP which reliably puts the device into Doze mode.
    KEYCODE_POWER (26) can be intercepted by the system on some devices.
    """
    if device is None:
        device = get_device()
    device.shell("input keyevent 223", timeout=config.SHELL_TIMEOUT_FAST)
    return {"slept": True, "method": "sleep_key"}


def shutdown_device(device: adbutils.AdbDevice | None = None) -> dict:
    """Power off the device completely via 'reboot -p'.

    The device will disconnect from ADB. Use only at end of session.
    Requires physical power button to turn back on.
    """
    if device is None:
        device = get_device()
    device.shell("reboot -p", timeout=config.SHELL_TIMEOUT_NORMAL)
    _device_cache.pop(device.serial, None)
    release_lease(device.serial)
    return {"shutdown": True, "method": "reboot -p"}


def device_status(device: adbutils.AdbDevice | None = None) -> dict:
    """Get comprehensive device status: battery, screen, Wi-Fi, ADB health."""
    if device is None:
        device = get_device()

    result: dict = {"serial": device.serial, "device_type": device_type(device.serial)}

    # Battery
    try:
        raw = device.shell("dumpsys battery", timeout=config.SHELL_TIMEOUT_FAST)
        result["battery"] = {
            "level": _parse_dumpsys_value(raw, "level"),
            "status": _parse_dumpsys_value(raw, "status"),
            "temperature": _parse_dumpsys_value(raw, "temperature"),
            "power_source": _parse_dumpsys_value(raw, "AC powered", default="false"),
        }
    except Exception as exc:
        result["battery"] = {"error": str(exc)}

    # Screen state
    result["screen_on"] = is_screen_on(device)

    # Wi-Fi
    try:
        wifi_raw = device.shell("dumpsys wifi 2>/dev/null | grep -m1 'Wi-Fi is'", timeout=5).strip()
        result["wifi"] = "enabled" in wifi_raw if wifi_raw else None
    except Exception:
        result["wifi"] = None

    # ADB connection
    result["online"] = True  # If we got here, it's online

    return result


def _parse_dumpsys_value(raw: str, key: str, default: str = "") -> str:
    """Extract a 'key: value' line from dumpsys output."""
    m = re.search(rf"\s+{key}:\s+(.+)", raw)
    return m.group(1).strip() if m else default


# ══════════════════════════════════════════════════════════════════════════════
# Screen Timeout Management
# ══════════════════════════════════════════════════════════════════════════════


def extend_screen_timeout(seconds: int | None = None, device: adbutils.AdbDevice | None = None):
    """Extend screen timeout to keep display on during active use.

    Saves the original timeout value (per serial) so it can be restored later.
    """
    if device is None:
        device = get_device()
    serial = device.serial

    # Save original (once per device — a second extend must not overwrite it)
    if serial not in _original_screen_timeout:
        try:
            current = device.shell(
                "settings get system screen_off_timeout",
                timeout=config.SHELL_TIMEOUT_FAST,
            ).strip()
            if current.isdigit():
                _original_screen_timeout[serial] = int(current)
        except Exception:
            _original_screen_timeout[serial] = 60000  # fallback: 1 minute

    new_timeout = (seconds if seconds is not None else config.SCREEN_ON_TIMEOUT_SECONDS) * 1000
    try:
        device.shell(
            f"settings put system screen_off_timeout {new_timeout}",
            timeout=config.SHELL_TIMEOUT_FAST,
        )
        log("INFO", f"Screen timeout on {serial}: {new_timeout}ms "
             f"(saved original: {_original_screen_timeout.get(serial)}ms)")
    except Exception as exc:
        log("WARNING", f"Could not extend screen timeout: {exc}")


def restore_screen_timeout(device: adbutils.AdbDevice | None = None):
    """Restore original screen_off_timeout on every device we extended.

    With `device` given, restores just that device. Without it (atexit /
    restore_all), best-effort across all serials we extended this session.
    """
    if not _original_screen_timeout:
        return
    if device is not None:
        targets = [device]
    else:
        targets = []
        for serial in list(_original_screen_timeout):
            d = _device_cache.get(serial)
            if d is None:
                # Handle gone (device offline) — leave the saved value so a
                # later restore can still try.
                continue
            targets.append(d)
    for d in targets:
        saved = _original_screen_timeout.get(d.serial)
        if saved is None:
            continue
        try:
            d.shell(
                f"settings put system screen_off_timeout {saved}",
                timeout=config.SHELL_TIMEOUT_FAST,
            )
            log("INFO", f"Screen timeout restored to {saved}ms on {d.serial}")
            _original_screen_timeout.pop(d.serial, None)
        except Exception as exc:
            log("WARNING", f"Could not restore screen timeout on {d.serial}: {exc}")


# ══════════════════════════════════════════════════════════════════════════════
# Screen Brightness Management
# ══════════════════════════════════════════════════════════════════════════════


def lower_brightness(device: adbutils.AdbDevice | None = None):
    """Reduce screen brightness to minimum to save power and reduce OLED burn-in.

    Saves original brightness and auto-brightness mode (per serial) so they
    can be restored.
    """
    if device is None:
        device = get_device()
    serial = device.serial

    # Save original values (once per device)
    if serial not in _original_brightness:
        try:
            cur = device.shell(
                "settings get system screen_brightness",
                timeout=config.SHELL_TIMEOUT_FAST,
            ).strip()
            if cur.isdigit():
                _original_brightness[serial] = int(cur)
        except Exception:
            _original_brightness[serial] = 141

    if serial not in _original_brightness_mode:
        try:
            cur = device.shell(
                "settings get system screen_brightness_mode",
                timeout=config.SHELL_TIMEOUT_FAST,
            ).strip()
            if cur.isdigit():
                _original_brightness_mode[serial] = int(cur)
        except Exception:
            _original_brightness_mode[serial] = 1

    # Disable auto-brightness
    try:
        device.shell("settings put system screen_brightness_mode 0", timeout=config.SHELL_TIMEOUT_FAST)
    except Exception as exc:
        log("WARNING", f"Could not disable auto-brightness: {exc}")

    # Set to minimum
    try:
        device.shell(
            f"settings put system screen_brightness {config.SCREEN_BRIGHTNESS_MIN}",
            timeout=config.SHELL_TIMEOUT_FAST,
        )
        log("INFO", f"Brightness on {serial}: {config.SCREEN_BRIGHTNESS_MIN} "
             f"(saved: {_original_brightness.get(serial)}, "
             f"mode={_original_brightness_mode.get(serial)})")
    except Exception as exc:
        log("WARNING", f"Could not lower brightness: {exc}")


def restore_brightness(device: adbutils.AdbDevice | None = None):
    """Restore original brightness level and auto-brightness mode.

    With `device` given, restores just that device. Without it (atexit /
    restore_all), best-effort across all serials we dimmed this session.
    Nothing was dimmed → no device I/O at all (the atexit handler used to
    connect to a real device even when this process never dimmed it).
    """
    if not _original_brightness and not _original_brightness_mode:
        return
    if device is not None:
        targets = [device]
    else:
        targets = []
        for serial in set(_original_brightness) | set(_original_brightness_mode):
            d = _device_cache.get(serial)
            if d is None:
                continue
            targets.append(d)
    for d in targets:
        serial = d.serial
        saved = _original_brightness.get(serial)
        if saved is not None:
            try:
                d.shell(
                    f"settings put system screen_brightness {saved}",
                    timeout=config.SHELL_TIMEOUT_FAST,
                )
                _original_brightness.pop(serial, None)
            except Exception as exc:
                log("WARNING", f"Could not restore brightness on {serial}: {exc}")

        saved_mode = _original_brightness_mode.get(serial)
        if saved_mode is not None:
            try:
                d.shell(
                    f"settings put system screen_brightness_mode {saved_mode}",
                    timeout=config.SHELL_TIMEOUT_FAST,
                )
                _original_brightness_mode.pop(serial, None)
            except Exception as exc:
                log("WARNING", f"Could not restore brightness mode on {serial}: {exc}")

        if serial not in _original_brightness and serial not in _original_brightness_mode:
            log("INFO", f"Brightness restored on {serial}")


# ══════════════════════════════════════════════════════════════════════════════
# Session restore (all in one call — for atexit / cleanup)
# ══════════════════════════════════════════════════════════════════════════════


def restore_all_device_state():
    """Restore screen timeout and brightness on every device we touched, and
    release every lease this process holds.

    Best-effort: failures in one restore don't block the others.
    Call this from atexit or on explicit session cleanup.
    """
    for name, fn in [
        ("screen timeout", restore_screen_timeout),
        ("brightness", restore_brightness),
    ]:
        try:
            fn()
        except Exception as exc:
            log("WARNING", f"Could not restore {name}: {exc}")

    for serial in list(_held_serials):
        release_lease(serial)
    _held_serials.clear()
