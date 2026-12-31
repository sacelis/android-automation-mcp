from __future__ import annotations

import os
import sys
from pathlib import Path

# ── Config file loading ───────────────────────────────────────────────────────
# Loads from first existing file in order:
#   1. .android-automation.yaml (repo root / cwd)
#   2. ~/.config/android-automation.yaml (user)
#   3. /etc/android-automation.yaml (system)
# Environment variables ALWAYS override file config.
def _load_config_file() -> dict:
    import yaml
    config_paths = [
        Path.cwd() / ".android-automation.yaml",
        Path.home() / ".config" / "android-automation.yaml",
        Path("/etc/android-automation.yaml"),
    ]
    for path in config_paths:
        if path.exists():
            try:
                with open(path) as f:
                    return yaml.safe_load(f) or {}
            except Exception:
                pass
    return {}

_FILE_CONFIG = _load_config_file()

def _get(key: str, default: str = "") -> str:
    """Env var takes precedence over config file. Returns string."""
    val = os.environ.get(key)
    if val is not None:
        return val
    file_val = _FILE_CONFIG.get(key, default)
    # Config file can have bool/int; coerce to string
    return str(file_val)

def _get_raw(key: str):
    """Get raw value from env or config file (preserves type)."""
    if key in os.environ:
        return os.environ[key]
    return _FILE_CONFIG.get(key)

def _get_int(key: str, default: int) -> int:
    val = _get_raw(key)
    if val is None:
        return default
    return int(val)

def _get_bool(key: str, default: bool = False) -> bool:
    val = _get_raw(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).lower() in ("1", "true", "yes", "on")

def _compute_config() -> dict:
    """Compute all config values from current env + file config."""
    return {
        "ADB_HOST": _get("ADB_SERVER_HOST", "localhost"),
        "ADB_PORT": _get_int("ADB_SERVER_PORT", 5037),
        "SCREENSHOT_DIR": Path(_get("SCREENSHOT_DIR", "/tmp/screenshots")),
        "EMULATOR_SERIAL": _get("EMULATOR_SERIAL", ""),
        "DEVICE_SERIAL": _get("ANDROID_SERIAL", _get("EMULATOR_SERIAL", "")),
        "PINNED_SERIAL": _get("ANDROID_AUTOMATION_PIN_DEVICE", "").strip(),
        "SESSION_STATE_TTL_SECONDS": _get_int("ANDROID_AUTOMATION_SESSION_TTL", 43200),
        # Optional HTTP service. Empty (the default) means: use the local SDK emulator.
        "EMULATOR_API_URL": _get("EMULATOR_API_URL", "").strip(),
        "EMULATOR_AVD": _get("EMULATOR_AVD", "").strip(),
        "EMULATOR_EXTRA_ARGS": _get("EMULATOR_EXTRA_ARGS", "").strip(),
        "BOOT_TIMEOUT": _get_int("EMULATOR_BOOT_TIMEOUT", 180),
        # Longest `emulator(action="start")` blocks the MCP call (#2); capped by BOOT_TIMEOUT.
        "START_DEADLINE": _get_int("EMULATOR_START_DEADLINE", 90),
        "MAX_PAYLOAD_BYTES": _get_int("ANDROID_AUTOMATION_MAX_PAYLOAD_BYTES", 12000),
        "LOG_PAYLOADS": _get_bool("ANDROID_AUTOMATION_LOG_PAYLOADS"),
        "TOOL_PROFILE": _get("ANDROID_AUTOMATION_TOOL_PROFILE", "full").strip().lower(),
        # How the view tree is read: "dump" (default) or "server" (ui_server.py).
        "UI_BACKEND": _get("ANDROID_AUTOMATION_UI_BACKEND", "dump").strip().lower() or "dump",
        "DEVICE_LEASES_DIR": Path(_get("DEVICE_LEASES_DIR", str(Path(_get("SCREENSHOT_DIR", "/tmp/screenshots")).parent / ".leases"))),
        "DEVICE_LEASE_TTL": _get_int("DEVICE_LEASE_TTL", 300),
        "DEVICE_QUEUE_WAIT_SECONDS": _get_int("DEVICE_QUEUE_WAIT", 30),
        "SCREEN_ON_TIMEOUT_SECONDS": _get_int("SCREEN_ON_TIMEOUT", 300),
        "SWIPE_WAKE_DURATION_MS": _get_int("SWIPE_DURATION", 100),
        # One flows folder: when set, the only directory flows are searched in.
        "FLOWS_DIR": _get("ANDROID_AUTOMATION_FLOWS_DIR", "").strip(),
    }

def reload_config(*, from_disk: bool = True):
    """Reload config file (useful for tests or config changes at runtime).
    
    Args:
        from_disk: If True (default), re-reads config file from disk.
                   If False, uses current _FILE_CONFIG (useful for tests
                   that manually set _FILE_CONFIG).
    """
    global _FILE_CONFIG
    if from_disk:
        _FILE_CONFIG = _load_config_file()
    # Recompute all config values and update module namespace
    module = sys.modules[__name__]
    for k, v in _compute_config().items():
        setattr(module, k, v)

# Initial computation
for k, v in _compute_config().items():
    setattr(sys.modules[__name__], k, v)

# ── Constants (not from config) ───────────────────────────────────────────────
EMULATOR_LOCK_TTL = 300
ACTIVITY_CACHE_TTL = 3
EMULATOR_SESSION = "main"
DEVICE_QUEUE_POLL_INTERVAL = 1.0
DEVICE_QUEUE_TOKEN_MAX_AGE = 120

# Screen timeout (seconds) applied by keep_screen_on. 0 = never sleep.
# Swipe duration for wake-up unlock gesture (milliseconds)
SWIPE_UNLOCK_START_FRACTION = 0.85
# Fraction of screen height where the wake-up swipe ends (middle)
SWIPE_UNLOCK_END_FRACTION = 0.35

# Minimum screen brightness (1 = dimmest visible; 0 can kill backlight on OLED)
SCREEN_BRIGHTNESS_MIN = 1
# Fraction of screen height where the wake-up swipe starts (bottom)
SWIPE_UNLOCK_START_FRACTION = 0.85
# Fraction of screen height where the wake-up swipe ends (middle)
SWIPE_UNLOCK_END_FRACTION = 0.35

# Minimum screen brightness (1 = dimmest visible; 0 can kill backlight on OLED)
SCREEN_BRIGHTNESS_MIN = 1

KEYCODES: dict[str, int] = {
    "BACK": 4,
    "HOME": 3,
    "MENU": 82,
    "ENTER": 66,
    "DELETE": 67,
    "TAB": 61,
    "SPACE": 62,
    "DPAD_UP": 19,
    "DPAD_DOWN": 20,
    "DPAD_LEFT": 21,
    "DPAD_RIGHT": 22,
    "VOLUME_UP": 24,
    "VOLUME_DOWN": 25,
    "POWER": 26,
}

SHELL_TIMEOUT_FAST = 5
SHELL_TIMEOUT_NORMAL = 10
SHELL_TIMEOUT_SCREENCAP = 15
SHELL_TIMEOUT_UI_DUMP = 30
SHELL_TIMEOUT_CAT = 15
SHELL_TIMEOUT_DUMPSYS = 15
SHELL_TIMEOUT_BOOT_CHECK = 10

# Flow engine: wall-clock budget for one flow step (plus any wait the step
# itself declares). A step still running after this is reported as an `error`
# outcome (device unreachable) instead of hanging the run.
FLOW_STEP_TIMEOUT_S = _get_int("FLOW_STEP_TIMEOUT_S", 120)

# Flow size warning: a flow with more steps than this gets a warning (never an
# error). A flow can raise its own limit with a top-level `max_steps:` key.
FLOW_MAX_STEPS = _get_int("ANDROID_AUTOMATION_FLOW_MAX_STEPS", 24)

ELEMENT_TYPES: dict[str, str] = {
    "button": "Button",
    "text": "TextView",
    "textview": "TextView",
    "label": "TextView",
    "input": "EditText",
    "field": "EditText",
    "edittext": "EditText",
    "image": "ImageView",
    "imageview": "ImageView",
    "checkbox": "CheckBox",
    "switch": "Switch",
    "toggle": "Switch",
    "radio": "RadioButton",
    "radiobutton": "RadioButton",
    "list": "ListView",
    "recycler": "RecyclerView",
    "recyclerview": "RecyclerView",
    "scroll": "ScrollView",
    "scrollview": "ScrollView",
    "progress": "ProgressBar",
    "progressbar": "ProgressBar",
    "seekbar": "SeekBar",
    "slider": "SeekBar",
    "spinner": "Spinner",
    "dropdown": "Spinner",
    "webview": "WebView",
}

DIGIT_KEYCODES = {str(i): 7 + i for i in range(10)}

SCROLLABLE_CLASSES = frozenset({
    "scrollview", "recyclerview", "listview",
    "horizontalscrollview", "nestedscrollview",
    "gridview", "viewpager",
})

_DIALOG_FLAGS = frozenset({"DIM_BEHIND", "WATCH_OUTSIDE_TOUCH", "NOT_TOUCH_MODAL"})
APP_WINDOW_TYPES = frozenset({
    "BASE_APPLICATION", "APPLICATION", "APPLICATION_OVERLAY",
    "DIALOG", "POPUP_WINDOW", "DRAWN_APPLICATION",
})
SYSTEM_PACKAGES = {"com.android.systemui", "com.google.android.tts",
                     "com.google.android.inputmethod.latin"}
