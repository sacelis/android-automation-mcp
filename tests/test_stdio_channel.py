"""Regression tests: the stdio JSON-RPC channel must stay byte-clean (#27).

The original bug: adbutils' install() dprints its progress to stdout
("push apk to device: ...", "install to android system ...", "successfully
installed ..."). For a stdio MCP server fd 1 IS the protocol — the stray
lines corrupted the JSON-RPC stream until the client tore the transport
down (66 "Invalid MCP stdio message" parse errors, then exit code 1).
"""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation import device as device_module
from android_automation import tools, device as dev

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# install_apk must not let the library print
# ---------------------------------------------------------------------------

class RecordingDevice:
    def __init__(self):
        self.calls: list[str] = []
        self.install_kwargs: dict = {}

    def uninstall(self, package):
        self.calls.append(f"uninstall {package}")

    def shell(self, command, timeout=None):
        self.calls.append(command)
        if command.startswith("pm path"):
            return ""
        return "priority=0 preferredOrder=0\ncom.example.app/.MainActivity"

    def install(self, apk_path, flags=None, **kwargs):
        self.calls.append(f"install {apk_path} {flags}")
        self.install_kwargs = kwargs


def test_install_apk_passes_silent_and_nolaunch(tmp_path, monkeypatch, capsys):
    device = RecordingDevice()
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")
    monkeypatch.setattr(tools.dev, "get_device", lambda: device)
    monkeypatch.setattr(
        tools.dev, "launch_and_supervise",
        lambda *a, **k: {"status": "ok", "current_activity": "com.example.app/.MainActivity"},
    )

    apk = tmp_path / "app-debug.apk"
    apk.write_bytes(b"apk")
    # Set route serial for the explicit device check
    token = dev.set_route_serial("emulator-5554")
    try:
        tools.handle_install_apk(
            {"apk_path": str(apk), "launch": True, "force_reinstall": True, "serial": "emulator-5554"}
        )
    finally:
        dev.reset_route_serial(token)

    # adbutils must be told to keep its prints off fd 1 (the protocol channel)
    assert device.install_kwargs.get("silent") is True
    assert device.install_kwargs.get("nolaunch") is True
    # the tool itself prints nothing to stdout either
    captured = capsys.readouterr()
    assert captured.out == ""
    # lifecycle logging lands in the durable log file (redirected per-test)
    log_text = Path(str(device_module.LOG_FILE)).read_text()
    assert "install_apk: " in log_text
    assert "install_apk done" in log_text


# ---------------------------------------------------------------------------
# the stdout guard: fd 1 + print() → stderr, protocol on a private fd
# ---------------------------------------------------------------------------

GUARD_SNIPPET = r"""
import os, sys
from android_automation.server import _guard_stdout
proto_fd = _guard_stdout()
print("STRAY_PRINT_LINE")               # Python print → must land on stderr
os.write(1, b"STRAY_FD1_LINE\n")       # child-style fd write → stderr
os.write(proto_fd, b'{"protocol": "only-json-here"}\n')
"""


def test_guard_sends_strays_to_stderr_not_stdout(tmp_path):
    env = dict(os.environ, SCREENSHOT_DIR=str(tmp_path))
    proc = subprocess.run(
        [sys.executable, "-c", GUARD_SNIPPET],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == '{"protocol": "only-json-here"}\n'
    assert "STRAY_PRINT_LINE" in proc.stderr
    assert "STRAY_FD1_LINE" in proc.stderr


# ---------------------------------------------------------------------------
# end-to-end: the guarded channel still speaks pure JSON-RPC
# ---------------------------------------------------------------------------

def _readline_with_timeout(stream, seconds: float = 30.0) -> str:
    result: list[str] = []
    thread = threading.Thread(target=lambda: result.append(stream.readline()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "MCP server did not answer initialize in time"
    return result[0]


def test_initialize_handshake_survives_guard(tmp_path):
    env = dict(os.environ, SCREENSHOT_DIR=str(tmp_path))
    proc = subprocess.Popen(
        [sys.executable, "-m", "android_automation"],
        cwd=REPO_ROOT, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        request = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0"},
            },
        })
        proc.stdin.write(request + "\n")
        proc.stdin.flush()

        line = _readline_with_timeout(proc.stdout)
        assert line, "server produced no stdout response"
        response = json.loads(line)  # stdout must be pure JSON-RPC
        assert response["id"] == 1
        assert response["result"]["serverInfo"]["name"] == "android-automation"
    finally:
        proc.stdin.close()
        proc.wait(timeout=30)

    # nothing else ever hit stdout: startup logs and the guard line went to stderr
    assert proc.stdout.read() == ""
    assert proc.returncode == 0
    stderr_text = proc.stderr.read()
    assert "stdio guard" in stderr_text
