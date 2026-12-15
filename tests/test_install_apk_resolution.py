"""Regression tests for install_apk package resolution + honest failure reporting.

The original bug: `_resolve_package_name` hardcoded `~/Android/Sdk/build-tools/<ver>/aapt`,
so wherever the SDK lived elsewhere it returned None, and `handle_install_apk` silently
skipped uninstall/wipe/launch while still reporting success. A failed uninstall was also
swallowed by a bare `except: pass`.
"""

import os
import struct
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation import tools, session_scope, device as dev


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _axml_string_pool(strings: list[str]) -> bytes:
    offsets: list[int] = []
    blob = b""
    for text in strings:
        offsets.append(len(blob))
        blob += struct.pack("<H", len(text)) + text.encode("utf-16-le") + b"\x00\x00"
    while len(blob) % 4:
        blob += b"\x00"
    header_size = 28
    strings_start = header_size + 4 * len(strings)
    body = struct.pack(
        "<IIIII", len(strings), 0, 0, strings_start, 0,
    )
    size = 8 + len(body) + 4 * len(strings) + len(blob)
    return (
        struct.pack("<HHI", 0x0001, header_size, size)
        + body
        + b"".join(struct.pack("<I", off) for off in offsets)
        + blob
    )


def _axml_manifest(package: str) -> bytes:
    """Minimal binary AndroidManifest.xml: <manifest package="..."/>"""
    strings = ["manifest", "package", package]
    pool = _axml_string_pool(strings)
    attribute = (
        struct.pack("<III", 0xFFFFFFFF, 1, 2)  # ns, name="package", raw=package
        + struct.pack("<HBBI", 8, 0, 0x03, 2)  # typed value: TYPE_STRING -> index 2
    )
    attr_ext = struct.pack(
        "<IIHHHHHH", 0xFFFFFFFF, 0, 20, 20, 1, 0, 0, 0,
    )  # ns, name="manifest", attrStart, attrSize, attrCount, id/class/style
    node = struct.pack("<II", 1, 0xFFFFFFFF)  # lineNumber, comment
    size = 8 + len(node) + len(attr_ext) + len(attribute)
    start = (
        struct.pack("<HHI", 0x0102, 16, size)
        + node
        + attr_ext
        + attribute
    )
    total = 8 + len(pool) + len(start)
    return struct.pack("<HHI", 0x0003, 8, total) + pool + start


class FakeDevice:
    def __init__(self, *, uninstall_error=None, install_error=None, still_installed=False,
                 resolve_activity="priority=0 preferredOrder=0\ncom.example.app/.MainActivity"):
        self.calls: list[str] = []
        self._uninstall_error = uninstall_error
        self._install_error = install_error
        self._still_installed = still_installed
        self._resolve_activity = resolve_activity
        self.installed = False
        self.install_kwargs: dict = {}

    def uninstall(self, package):
        self.calls.append(f"uninstall {package}")
        if self._uninstall_error:
            raise RuntimeError(self._uninstall_error)

    def shell(self, command, timeout=None):
        self.calls.append(command)
        if command.startswith("pm path"):
            return "package:/data/app/x/base.apk\n" if self._still_installed else ""
        return self._resolve_activity

    def install(self, apk_path, flags=None, **kwargs):
        self.calls.append(f"install {apk_path} {flags}")
        self.install_kwargs = kwargs
        if self._install_error:
            raise RuntimeError(self._install_error)
        self.installed = True


@pytest.fixture(autouse=True)
def _clear_tool_cache():
    tools._find_build_tool.cache_clear()
    yield
    tools._find_build_tool.cache_clear()


# ---------------------------------------------------------------------------
# SDK discovery
# ---------------------------------------------------------------------------

def test_find_build_tool_follows_android_home(tmp_path, monkeypatch):
    version_dir = tmp_path / "build-tools" / "99.0.0"
    version_dir.mkdir(parents=True)
    aapt = version_dir / "aapt"
    aapt.write_text("#!/bin/sh\nexit 0\n")
    aapt.chmod(0o755)

    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)

    assert tools._find_build_tool("aapt") == str(aapt)


def test_find_build_tool_prefers_newest_build_tools(tmp_path, monkeypatch):
    for version in ("34.0.0", "36.0.0", "35.0.1"):
        d = tmp_path / "build-tools" / version
        d.mkdir(parents=True)
        binary = d / "aapt2"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)

    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)

    assert tools._find_build_tool("aapt2") == str(tmp_path / "build-tools" / "36.0.0" / "aapt2")


def test_resolve_package_name_uses_env_sdk_aapt(tmp_path, monkeypatch):
    version_dir = tmp_path / "build-tools" / "36.0.0"
    version_dir.mkdir(parents=True)
    aapt = version_dir / "aapt"
    aapt.write_text("#!/bin/sh\necho \"package: name='com.example.app' versionCode='1'\"\n")
    aapt.chmod(0o755)

    apk = tmp_path / "app.apk"
    apk.write_bytes(b"not a real apk")

    monkeypatch.setenv("ANDROID_HOME", str(tmp_path))
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)

    assert tools._resolve_package_name(str(apk)) == "com.example.app"


# ---------------------------------------------------------------------------
# Binary manifest fallback (no aapt available)
# ---------------------------------------------------------------------------

def test_binary_manifest_parser_reads_package():
    assert tools._package_from_binary_manifest(_axml_manifest("com.example.app")) == "com.example.app"


def test_binary_manifest_parser_rejects_garbage():
    assert tools._package_from_binary_manifest(b"") is None
    assert tools._package_from_binary_manifest(b"\x00" * 32) is None


def test_package_from_apk_uses_zip_manifest(tmp_path):
    apk = tmp_path / "fake.apk"
    with zipfile.ZipFile(apk, "w") as archive:
        archive.writestr("AndroidManifest.xml", _axml_manifest("com.example.fromzip"))
    assert tools._package_from_apk(str(apk)) == "com.example.fromzip"


def test_resolve_package_name_falls_back_to_manifest(tmp_path, monkeypatch):
    apk = tmp_path / "fake.apk"
    with zipfile.ZipFile(apk, "w") as archive:
        archive.writestr("AndroidManifest.xml", _axml_manifest("com.example.fallback"))
    monkeypatch.setattr(tools, "_find_build_tool", lambda name: None)
    monkeypatch.setattr(tools.dev, "get_device", lambda: FakeDevice())
    assert tools._resolve_package_name(str(apk)) == "com.example.fallback"


# ---------------------------------------------------------------------------
# handle_install_apk reporting
# ---------------------------------------------------------------------------

def _install_args(tmp_path, **overrides):
    apk = tmp_path / "app-debug.apk"
    apk.write_bytes(b"apk")
    args = {"apk_path": str(apk), "launch": True, "force_reinstall": True, "serial": "emulator-5554"}
    args.update(overrides)
    return args, str(apk)


def _payload(result):
    import json

    return json.loads(result[0].text)


def _with_session(fn):
    """Wrap a test function to run within a session context."""
    def wrapper(*args, **kwargs):
        token = session_scope.begin_call("test_session")
        try:
            return fn(*args, **kwargs)
        finally:
            session_scope.end_call(token)
    return wrapper


def _call_install_apk(args):
    """Call handle_install_apk with route serial set from args."""
    token = dev.set_route_serial(args.get("serial", "emulator-5554"))
    try:
        return tools.handle_install_apk(args)
    finally:
        dev.reset_route_serial(token)


def test_unresolved_package_is_reported_not_silent(tmp_path, monkeypatch):
    device = FakeDevice()
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: None)
    monkeypatch.setattr(tools.dev, "get_device", lambda: device)

    args, apk = _install_args(tmp_path)
    payload = _payload(_call_install_apk(args))

    assert payload["installed_ok"] is True
    assert payload["package"] is None
    assert "package_unresolved" in payload["steps"]
    warnings = " ".join(payload["warnings"])
    assert "uninstall" in warnings and "launch" in warnings
    assert payload["foreground"] is False
    # nothing was silently "handled": no uninstall was attempted
    assert not any(call.startswith("uninstall") for call in device.calls)


def test_failed_uninstall_reports_data_preserved(tmp_path, monkeypatch):
    device = FakeDevice(uninstall_error="DELETE_FAILED_INTERNAL_ERROR")
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")
    monkeypatch.setattr(tools.dev, "get_device", lambda: device)

    args, _ = _install_args(tmp_path)
    payload = _payload(_call_install_apk(args))

    assert "uninstall_failed" in payload["steps"]
    assert payload["data_preserved"] is True
    assert "DELETE_FAILED_INTERNAL_ERROR" in payload["uninstall_error"]
    assert any("data" in warning for warning in payload["warnings"])
    assert payload["installed_ok"] is True


def test_uninstall_that_leaves_package_is_reported(tmp_path, monkeypatch):
    device = FakeDevice(still_installed=True)
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")
    monkeypatch.setattr(tools.dev, "get_device", lambda: device)

    args, _ = _install_args(tmp_path)
    payload = _payload(_call_install_apk(args))

    assert "uninstall_failed" in payload["steps"]
    assert payload["data_preserved"] is True


def test_signature_mismatch_returns_error_with_hint(tmp_path, monkeypatch):
    device = FakeDevice(
        install_error="Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: "
        "Existing package com.example.app signatures do not match newer version]",
    )
    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")
    monkeypatch.setattr(tools.dev, "get_device", lambda: device)

    args, _ = _install_args(tmp_path)
    payload = _payload(_call_install_apk(args))

    assert payload["installed_ok"] is False
    assert "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in payload["error"]
    assert "force_reinstall=true" in payload["hint"]
    assert payload["data_preserved"] is False  # the uninstall did happen


def test_successful_flow_still_launches(tmp_path, monkeypatch):
    device = FakeDevice()
    launched = {}

    def _launch(component, package_hint=None, timeout=0):
        launched["component"] = component
        return {"status": "ok", "current_activity": component}

    monkeypatch.setattr(tools, "_resolve_package_name", lambda path: "com.example.app")
    monkeypatch.setattr(tools.dev, "get_device", lambda: device)
    monkeypatch.setattr(tools.dev, "launch_and_supervise", _launch)

    args, _ = _install_args(tmp_path)
    payload = _payload(_call_install_apk(args))

    assert payload["steps"] == ["uninstalled_previous", "installed", "launched"]
    assert payload["foreground"] is True
    assert payload["data_preserved"] is False
    assert launched["component"] == "com.example.app/.MainActivity"
