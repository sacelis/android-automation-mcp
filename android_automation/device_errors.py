"""Device-gone classification (#44).

One rule for every layer (tree dump, step runner): an ADB error whose root cause
is the device being gone or its transport dead is infrastructure loss, not a
test failure. A uiautomator failure on a live device is not.
"""

from __future__ import annotations

import re

from adbutils.errors import AdbConnectionError, AdbError, AdbTimeout


class DeviceUnreachable(RuntimeError):
    """The device is gone or unresponsive (ADB says so, or a step timed out)."""


# AdbError messages that mean the device/transport is gone. "device 'x' offline",
# "device x offline" and "device offline" are all matched; unauthorized is
# infrastructure too (the flow cannot fix it).
_GONE_RE = re.compile(
    r"device ('[^']*'|\S+)? ?not found"
    r"|device ('[^']*'|\S+)? ?offline"
    r"|no devices?/emulators? found"
    r"|unauthorized"
    r"|still authorizing"
    r"|connection (refused|reset|aborted)",
    re.IGNORECASE,
)

# Transient states ADB can report briefly while a device reconnects: retried a
# bounded number of times (see view_tree.get_view_xml) before giving up.
_TRANSIENT_RE = re.compile(
    r"device ('[^']*'|\S+)? ?offline|no devices?/emulators? found",
    re.IGNORECASE,
)


def is_transient_device_loss(exc: BaseException | None) -> bool:
    """True for "offline" / "no devices found": worth a short bounded retry."""
    return isinstance(exc, AdbError) and bool(_TRANSIENT_RE.search(str(exc)))


def _is_gone(exc: BaseException) -> bool:
    if isinstance(exc, DeviceUnreachable):
        return True
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError,
                        ConnectionAbortedError, BrokenPipeError, EOFError)):
        return True
    if isinstance(exc, AdbTimeout):
        return False  # a slow command is not proof the device is gone
    if isinstance(exc, AdbConnectionError):
        return True
    if isinstance(exc, AdbError):
        return bool(_GONE_RE.search(str(exc)))
    return False


def is_device_unreachable(exc: BaseException | None) -> bool:
    """True when ``exc`` (or its root cause chain) is an ADB device-gone error."""
    seen = 0
    while exc is not None and seen < 8:
        if _is_gone(exc):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False
