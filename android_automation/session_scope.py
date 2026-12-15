"""Per-session device targeting (opt-in, for clients that send a session ID).

This module provides OPTIONAL session-scoped device selection for MCP clients
that include a session identifier in the request `_meta` field. Clients that
don't send a session ID MUST pass `serial=` on every tool call, or configure a
default via ANDROID_SERIAL / ANDROID_AUTOMATION_PIN_DEVICE environment variables.

Supported `_meta` keys (in precedence order):
  - "ai.opencode/sessionID"      (OpenCode)
  - "mcp/sessionId"              (Generic MCP convention)
  - "session_id", "sessionId"    (Common aliases)
  - "client_session_id"          (Custom)

Clients without a recognized session ID are treated as stateless: they have no
implicit device selection, and unqualified calls will fail with a clear error
directing them to use `serial=` or set a default.
"""

from __future__ import annotations

import threading
import time
from contextvars import ContextVar
from typing import Any

from . import config

# `_meta` keys carrying a client session id, in precedence order.
# OpenCode sends "ai.opencode/sessionID"; generic clients should use "mcp/sessionId".
META_SESSION_KEYS: tuple[str, ...] = (
    "ai.opencode/sessionID",
    "mcp/sessionId",
    "session_id",
    "sessionId",
    "client_session_id",
)


class SessionDeviceError(RuntimeError):
    """Raised when an unidentified caller uses an unqualified tool call.

    The fix is to either:
      1. Pass `serial='<adb serial>'` on the tool call, OR
      2. Set ANDROID_SERIAL / ANDROID_AUTOMATION_PIN_DEVICE env var, OR
      3. Use a client that sends a session ID in `_meta` and call select_device() first.
    """

    def __init__(self, attached_sessions: int, selections: dict[str, str]):
        self.attached_sessions = attached_sessions
        self.selections = dict(selections)
        serials = sorted({s for s in self.selections.values() if s})
        super().__init__(
            "This tool call requires a target device. "
            f"{attached_sessions} session(s) with device selections are attached "
            f"({', '.join(serials) or 'none'}), but this call carries no session ID "
            "(no _meta.mcp/sessionId). "
            "Fix: pass serial='<adb serial>' on this call, or set ANDROID_SERIAL "
            "environment variable, or use a client that sends a session ID."
        )


_lock = threading.Lock()
# session_id -> the serial that session selected
_selections: dict[str, str] = {}
# session_id -> monotonic time of its last call (drives the attached count)
_last_seen: dict[str, float] = {}
# The session scope of the call currently executing on this task/thread.
_current: ContextVar[str | None] = ContextVar("aa_session_key", default=None)


def _prune(now: float) -> None:
    """Forget sessions that have not called within the TTL."""
    ttl = config.SESSION_STATE_TTL_SECONDS
    if ttl <= 0:
        return
    cutoff = now - ttl
    for key in [k for k, seen in _last_seen.items() if seen < cutoff]:
        _last_seen.pop(key, None)
        _selections.pop(key, None)


def _meta_mapping(meta: Any) -> dict:
    """Normalize an MCP `_meta` (pydantic model or plain dict) to a dict."""
    if meta is None:
        return {}
    if isinstance(meta, dict):
        return meta
    extra = getattr(meta, "model_extra", None)
    if isinstance(extra, dict):
        return extra
    if hasattr(meta, "model_dump"):
        try:
            return meta.model_dump(by_alias=True)
        except Exception:
            return {}
    return {}


def session_key_from_meta(meta: Any) -> str | None:
    """Extract a client session id from a tools/call `_meta`, or None."""
    data = _meta_mapping(meta)
    for name in META_SESSION_KEYS:
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def begin_call(key: str | None):
    """Enter a tool call as session `key`; returns the ContextVar token."""
    now = time.monotonic()
    with _lock:
        _prune(now)
        if key is not None:
            _last_seen[key] = now
    return _current.set(key)


def end_call(token) -> None:
    """Leave the tool call (restore the previous session scope)."""
    try:
        _current.reset(token)
    except Exception:
        _current.set(None)


def current_key() -> str | None:
    """The session id of the call being executed (None = unidentified)."""
    return _current.get()


def session_count() -> int:
    """How many client sessions are attached (called within the TTL)."""
    now = time.monotonic()
    with _lock:
        _prune(now)
        return len(_last_seen)


def shared() -> bool:
    """True when more than one client session shares this process."""
    return session_count() > 1


def remember(serial: str) -> None:
    """Make `serial` the current session's default (empty clears it).

    Only works for calls that have a session ID (current_key() is not None).
    Unidentified callers must use serial= on each call.
    """
    serial = (serial or "").strip()
    key = _current.get()
    if key is None:
        # No session ID — this caller cannot have a persistent selection.
        # The error will be raised in selection() if they try an unqualified call.
        return
    now = time.monotonic()
    with _lock:
        _prune(now)
        _last_seen[key] = now
        if serial:
            _selections[key] = serial
        else:
            _selections.pop(key, None)


def selection_for(key: str | None) -> str | None:
    """The serial `key` selected, ignoring everyone else's. Returns None if key has no selection."""
    if key is None:
        return None
    now = time.monotonic()
    with _lock:
        _prune(now)
        return _selections.get(key)


def selection() -> str | None:
    """The serial THIS caller's unqualified calls target.

    Returns the session's selection if the caller has a session ID.
    Returns None if the caller has no session ID (they must use serial=).
    """
    key = _current.get()
    if key is None:
        return None  # Unidentified callers have no implicit device
    now = time.monotonic()
    with _lock:
        _prune(now)
        return _selections.get(key)


def peek() -> str | None:
    """`selection()` for display paths (log lines, activity cache): no raise."""
    return selection()


def describe() -> str:
    """`session=serial` list of live selections, for hints and log lines."""
    now = time.monotonic()
    with _lock:
        _prune(now)
        live = {k: s for k, s in _selections.items() if s}
    return ", ".join(f"{k}={s}" for k, s in live.items())


def reset() -> None:
    """Drop all session state (tests, or a fresh server process)."""
    with _lock:
        _selections.clear()
        _last_seen.clear()
    _current.set(None)
