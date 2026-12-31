from __future__ import annotations

import re

from . import config
from .device import call_cache_get, call_cache_put, get_device

# How long a tool call may reuse a viewport. The app can rotate by itself, so
# keep it short; our own input and `wm` commands drop it at once (device._watch).
VIEWPORT_MAX_AGE_S = 1.0


def get_viewport() -> dict:
    try:
        device = get_device()
        serial = getattr(device, "serial", None)
        if serial:
            cached = call_cache_get("viewport", serial, VIEWPORT_MAX_AGE_S)
            if cached:
                return dict(cached)
        viewport = _read_viewport(device)
        if serial:
            call_cache_put("viewport", serial, dict(viewport))
        return viewport
    except Exception:
        return {"x": 0, "y": 0, "w": 1080, "h": 1920}


def _read_viewport(device) -> dict:
    try:
        raw = device.shell("dumpsys window displays", timeout=config.SHELL_TIMEOUT_DUMPSYS)
        m = re.search(r"mAppBounds=Rect\((\d+),\s*(\d+)\s*-\s*(\d+),\s*(\d+)\)", raw)
        if m:
            return {
                "x": int(m[1]), "y": int(m[2]),
                "w": int(m[3]) - int(m[1]),
                "h": int(m[4]) - int(m[2]),
            }
    except Exception:
        pass
    size_raw = device.shell("wm size", timeout=config.SHELL_TIMEOUT_FAST).strip()
    w_str, h_str = size_raw.split(": ")[-1].split("x")
    return {"x": 0, "y": 0, "w": int(w_str), "h": int(h_str)}


def get_display() -> dict | None:
    """The whole display in the current orientation, as screenshots show it:
    ``{w, h, rotation}`` (rotation in degrees from the natural orientation).

    Unlike ``get_viewport`` (the app area, without system bars) this is what raw
    touch coordinates map onto. A ``wm size`` override is included. None when the
    device reports no size.
    """
    try:
        raw = get_device().shell("dumpsys window displays", timeout=config.SHELL_TIMEOUT_DUMPSYS)
        size = re.search(r"\binit=\d+x\d+.*?\bcur=(\d+)x(\d+)", raw)
        if size:  # `cur` is already rotated; the first display is the default one
            rot = re.search(r"mDisplayRotation=ROTATION_(\d+)", raw[size.end():])
            return {"w": int(size[1]), "h": int(size[2]),
                    "rotation": int(rot[1]) if rot else 0}
    except Exception:
        pass
    try:
        raw = get_device().shell("wm size", timeout=config.SHELL_TIMEOUT_FAST)
        sizes = re.findall(r"size:\s*(\d+)x(\d+)", raw)  # an override comes last
        if sizes:
            return {"w": int(sizes[-1][0]), "h": int(sizes[-1][1]), "rotation": 0}
    except Exception:
        pass
    return None


def get_top_window_z() -> int | None:
    """Return the z-position of the top (active) window in the stack.

    `dumpsys window windows` lists windows in z-order, so a window's index
    in the list is its z. This is a REAL window-level z (unlike the per-node
    draw-order hint) and lets the AI know a dialog/sheet window sits above
    the base activity.

    The top window is matched BY IDENTITY (same dict object returned by
    get_window_info) — matching by activity string is ambiguous because a
    Compose dialog window and its base activity share the same name.
    """
    try:
        info = get_window_info()
    except Exception:
        return None
    top = info.get("topWindow")
    windows = info.get("windows", [])
    if not top or not windows:
        return None
    for i, w in enumerate(windows):
        if w is top:
            return i
    return None


def get_window_info(device=None) -> dict:
    """Parse `dumpsys window windows`. ``device`` skips the lookup when given."""
    try:
        dev = device if device is not None else get_device()
        raw = dev.shell("dumpsys window windows", timeout=config.SHELL_TIMEOUT_DUMPSYS)
    except Exception:
        return {"error": "dumpsys window failed"}

    windows: list[dict] = []
    current: dict | None = None

    for line in raw.split("\n"):
        m = re.match(r"\s*Window\s*#\d+\s+Window\{[^\}]+\s+(\S+)\}", line)
        if m:
            if current:
                windows.append(current)
            current = {
                "activity": m[1],
                "type": "", "flags": [], "format": "opaque",
                "gravity": "", "frame": {}, "surfaceInsets": {},
                "package": "", "isDialog": False, "dialogSignals": [],
                "visible": True, "obscured": False,
            }
            continue

        if current is None:
            continue

        mt = re.search(r"\bty=(\S+)", line)
        if mt:
            current["type"] = mt[1]

        mf = re.search(r"\bfl=(\S.*?)(?:\s{2,}|\s*$)", line)
        if mf:
            current["flags"] = [f.strip() for f in mf[1].split() if f.strip()]

        mpf = re.search(r"\bpfl=(\S.*?)(?:\s{2,}|\s*$)", line)
        if mpf:
            current["pfl"] = [f.strip() for f in mpf[1].split() if f.strip()]

        fmt = re.search(r"\bfmt=(\S+)", line)
        if fmt:
            current["format"] = fmt[1]

        gr = re.search(r"\bgr=(\S+)", line)
        if gr:
            current["gravity"] = gr[1]

        si = re.search(r"surfaceInsets=Rect\((\d+),\s*(\d+)\s*-\s*(\d+),\s*(\d+)\)", line)
        if si:
            current["surfaceInsets"] = {
                "left": int(si[1]), "top": int(si[2]),
                "right": int(si[3]), "bottom": int(si[4]),
            }

        pk = re.search(r"\bpackage=(\S+)", line)
        if pk:
            current["package"] = pk[1]

        fr = re.search(r"Frames:.*frame=\[(\d+),(\d+)\]\[(\d+),(\d+)\]", line)
        if fr:
            current["frame"] = {
                "x": int(fr[1]), "y": int(fr[2]),
                "w": int(fr[3]) - int(fr[1]),
                "h": int(fr[4]) - int(fr[2]),
            }

        if "mViewVisibility=0x8" in line:
            current["visible"] = False
        if "mObscured=true" in line:
            current["obscured"] = True

    if current:
        windows.append(current)

    for w in windows:
        if w["type"] not in config.APP_WINDOW_TYPES:
            continue
        signals = []
        if w["format"] in ("TRANSPARENT", "TRANSLUCENT"):
            signals.append(w["format"])
        if "DIM_BEHIND" in w["flags"]:
            signals.append("DIM_BEHIND")
        if "CENTER" in w.get("gravity", ""):
            signals.append("CENTER")
        if "WATCH_OUTSIDE_TOUCH" in w["flags"]:
            signals.append("WATCH_OUTSIDE_TOUCH")
        insets = w.get("surfaceInsets", {})
        if any(v > 0 for v in insets.values()):
            signals.append("surfaceInsets")
        has_transparency = w["format"] in ("TRANSPARENT", "TRANSLUCENT")
        has_dialog_flag = bool(
            {"DIM_BEHIND", "WATCH_OUTSIDE_TOUCH", "NOT_TOUCH_MODAL"} & set(w["flags"])
        )
        is_overlay = w["type"] in ("APPLICATION_OVERLAY", "DIALOG", "POPUP_WINDOW")
        w["dialogSignals"] = signals
        w["isDialog"] = has_transparency and (has_dialog_flag or is_overlay or "CENTER" in w.get("gravity", ""))

    viewport = get_viewport()

    app_windows = [
        w for w in windows
        if w["type"] in config.APP_WINDOW_TYPES
        and w["visible"]
        and w.get("package", "") not in config.SYSTEM_PACKAGES
    ]

    dialog_windows = [w for w in app_windows if w["isDialog"] and w["visible"]]
    if dialog_windows:
        top = dialog_windows[-1]
    else:
        visible_apps = [w for w in app_windows if w["visible"] and not w.get("obscured")]
        top = visible_apps[-1] if visible_apps else (app_windows[-1] if app_windows else None)

    return {
        "windows": windows,
        "topWindow": top,
        "totalWindows": len(windows),
        "appWindows": len(app_windows),
        "imeVisible": any(w["type"] == "INPUT_METHOD" and w["visible"] for w in windows),
        "viewport": viewport,
    }
