from __future__ import annotations

"""Structured error codes for the MCP server.

Provides machine-readable error codes with human-readable messages and
remediation guidance for generic MCP clients (Claude Desktop, Cursor, etc.).
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ErrorCode:
    """A structured error code with metadata."""
    code: str
    message: str
    remediation: str
    http_status: int = 500


# ── Error Code Registry ───────────────────────────────────────────────────────
# Each code has: code, message, remediation, http_status

ERROR_CODES = {
    # Device/Connection errors
    "NO_DEVICE": ErrorCode(
        code="NO_DEVICE",
        message="No Android device found",
        remediation="Connect USB device with debugging enabled, start an emulator, or set ANDROID_SERIAL",
        http_status=503,
    ),
    "DEVICE_OFFLINE": ErrorCode(
        code="DEVICE_OFFLINE",
        message="Device is offline or unauthorized",
        remediation="Check USB connection, accept debugging prompt on device, or restart ADB (adb kill-server)",
        http_status=503,
    ),
    "DEVICE_UNAUTHORIZED": ErrorCode(
        code="DEVICE_UNAUTHORIZED",
        message="USB debugging not authorized on device",
        remediation="Check device screen and accept the USB debugging authorization prompt",
        http_status=403,
    ),
    "MULTIPLE_DEVICES": ErrorCode(
        code="MULTIPLE_DEVICES",
        message="Multiple devices connected; serial must be specified",
        remediation="Pass serial= on the tool call, set ANDROID_SERIAL env var, or use list_devices to choose",
        http_status=400,
    ),
    "PINNED_MISMATCH": ErrorCode(
        code="PINNED_MISMATCH",
        message="Server is pinned to a different device",
        remediation="This MCP instance is pinned to another device. Run a separate MCP instance per device, or use the correct serial.",
        http_status=409,
    ),
    "DEVICE_BUSY": ErrorCode(
        code="DEVICE_BUSY",
        message="Device is leased by another session",
        remediation="Wait for the lease to expire, or use a different device. Queue position: {queue_pos}",
        http_status=423,
    ),
    "LEASE_EXPIRED": ErrorCode(
        code="LEASE_EXPIRED",
        message="Device lease expired",
        remediation="Call select_device() again to acquire a new lease",
        http_status=410,
    ),

    # Session/Authentication errors
    "SESSION_REQUIRED": ErrorCode(
        code="SESSION_REQUIRED",
        message="Client must send session ID or serial=",
        remediation="Set mcp/sessionId in _meta (OpenCode) or pass serial= on each call (Claude Desktop, Cursor)",
        http_status=401,
    ),
    "SESSION_EXPIRED": ErrorCode(
        code="SESSION_EXPIRED",
        message="Session has expired",
        remediation="Call select_device() again to establish a new session",
        http_status=410,
    ),
    "INVALID_SESSION": ErrorCode(
        code="INVALID_SESSION",
        message="Invalid or unknown session ID",
        remediation="Ensure the session ID is correct and the session hasn't been cleaned up",
        http_status=401,
    ),

    # Input/Argument errors
    "INVALID_ARGUMENT": ErrorCode(
        code="INVALID_ARGUMENT",
        message="Invalid argument: {details}",
        remediation="Check the tool schema and provide valid arguments",
        http_status=400,
    ),
    "MISSING_REQUIRED_ARG": ErrorCode(
        code="MISSING_REQUIRED_ARG",
        message="Missing required argument: {arg_name}",
        remediation="Provide the required argument: {arg_name}",
        http_status=400,
    ),
    "AMBIGUOUS_ELEMENT": ErrorCode(
        code="AMBIGUOUS_ELEMENT",
        message="Multiple elements match the query",
        remediation="Use a more specific selector (resource-id, content-desc) or use tap(x,y) with coordinates",
        http_status=409,
    ),
    "ELEMENT_NOT_FOUND": ErrorCode(
        code="ELEMENT_NOT_FOUND",
        message="No element matching the criteria was found",
        remediation="Check the element exists on screen, try scrolling, or use get_ui_tree to inspect",
        http_status=404,
    ),

    # Operation errors
    "INSTALL_FAILED": ErrorCode(
        code="INSTALL_FAILED",
        message="APK installation failed: {details}",
        remediation="Check the APK path exists, device has storage, and app isn't blocked by Play Protect",
        http_status=500,
    ),
    "LAUNCH_FAILED": ErrorCode(
        code="LAUNCH_FAILED",
        message="Failed to launch activity: {details}",
        remediation="Verify the package name and that the app has a launchable main activity",
        http_status=500,
    ),
    "TIMEOUT": ErrorCode(
        code="TIMEOUT",
        message="Operation timed out: {details}",
        remediation="Increase the timeout, check device responsiveness, or try a simpler operation",
        http_status=504,
    ),
    "ADB_ERROR": ErrorCode(
        code="ADB_ERROR",
        message="ADB command failed: {details}",
        remediation="Check ADB connection, try 'adb kill-server && adb start-server', or restart the device",
        http_status=500,
    ),
    "SCREEN_OFF": ErrorCode(
        code="SCREEN_OFF",
        message="Device screen is off and could not be woken",
        remediation="Call device_power with action=wake first, or check device is not in deep sleep",
        http_status=503,
    ),

    # File/Resource errors
    "FILE_NOT_FOUND": ErrorCode(
        code="FILE_NOT_FOUND",
        message="File not found: {path}",
        remediation="Verify the file path exists and is accessible to the server process",
        http_status=404,
    ),
    "PERMISSION_DENIED": ErrorCode(
        code="PERMISSION_DENIED",
        message="Permission denied: {path}",
        remediation="Check file permissions and that the server process can access the path",
        http_status=403,
    ),
    "DISK_FULL": ErrorCode(
        code="DISK_FULL",
        message="Insufficient disk space",
        remediation="Free up space on the device or host, or reduce screenshot quality",
        http_status=507,
    ),

    # Internal errors
    "INTERNAL_ERROR": ErrorCode(
        code="INTERNAL_ERROR",
        message="Internal server error: {details}",
        remediation="Check server logs for details. Report if persistent.",
        http_status=500,
    ),
    "NOT_IMPLEMENTED": ErrorCode(
        code="NOT_IMPLEMENTED",
        message="Feature not implemented: {details}",
        remediation="This feature is not yet available in this version",
        http_status=501,
    ),
}


def get_error(code: str, **context: Any) -> ErrorCode:
    """Get an error code with context interpolation."""
    err = ERROR_CODES.get(code, ERROR_CODES["INTERNAL_ERROR"])
    if "{" in err.message or "{" in err.remediation:
        try:
            message = err.message.format(**context)
            remediation = err.remediation.format(**context)
        except KeyError:
            message = err.message
            remediation = err.remediation
        return ErrorCode(
            code=err.code,
            message=message,
            remediation=remediation,
            http_status=err.http_status,
        )
    return err


def format_error(code: str, **context: Any) -> dict:
    """Format an error as a dict for JSON response."""
    err = get_error(code, **context)
    return {
        "code": err.code,
        "message": err.message,
        "remediation": err.remediation,
        "context": context,
    }


def raise_error(code: str, **context: Any) -> None:
    """Raise an MCPError with the given code and context."""
    raise MCPError(code, **context)


class MCPError(Exception):
    """Structured exception for MCP tool errors."""

    def __init__(self, code: str, **context: Any):
        err = get_error(code, **context)
        self.code = err.code
        self.message = err.message
        self.remediation = err.remediation
        self.context = context
        self.http_status = err.http_status
        super().__init__(f"[{self.code}] {self.message} — {self.remediation}")

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "remediation": self.remediation,
            "context": self.context,
        }
