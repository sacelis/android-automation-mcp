from __future__ import annotations

import re
import time
from pathlib import Path

from .. import device as dev
from .. import config
from .. import text_entry as te
from .. import resolver as res
from .. import analysis as analysis
from .. import screenshot as sc
from ..view_tree import get_view_xml
from ..window import get_viewport
from .context import FlowContext
from .assertions import evaluate_condition
from .errors import StepFailed, ScreenUnreadable

SETTLE_S = 0.8


def _check_readable(r) -> None:
    if getattr(r, "unreadable", False):
        raise ScreenUnreadable(r.reason)


def _device():
    return dev.get_device()


def _snapshot() -> str | None:
    """The current UI tree, or None so the resolver takes its own dump.

    None on any failure keeps the resolver's own error handling (tree_error,
    device loss) exactly as it was.
    """
    try:
        return get_view_xml()
    except Exception:
        return None


def _tap_label(label: str, settle: bool = True) -> dict:
    r = res.resolve(label, strict=True)
    _check_readable(r)
    if not r.found:
        raise StepFailed(f"tap: '{label}' not found ({r.reason})")
    if r.ambiguous:
        raise StepFailed(f"tap: '{label}' ambiguous ({r.matches} matches) — use a more specific label")
    _device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
    if settle:
        time.sleep(SETTLE_S)
    return {"label": label, "x": r.x, "y": r.y, "bounds": r.bounds,
            "tiebreak": r.tiebreak}


def _tap_any(labels: list[str], settle: bool = True) -> dict:
    tried = []
    for label in labels:
        r = res.resolve(label, strict=True)
        _check_readable(r)
        tried.append(label)
        if r.found and not r.ambiguous:
            _device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
            if settle:
                time.sleep(SETTLE_S)
            return {"label": label, "x": r.x, "y": r.y, "tried": tried,
                    "tiebreak": r.tiebreak}
    raise StepFailed(f"tap_any: none of {labels} resolved uniquely (tried: {tried})")


def _set_text(label: str, value: str, hide_keyboard: bool = True) -> dict:
    xml = _snapshot()
    r = res.resolve_text_field(label, xml_str=xml, strict=True)
    _check_readable(r)
    if not r.found:
        raise StepFailed(f"set_text: editable field '{label}' not found ({r.reason})")
    if r.ambiguous:
        raise StepFailed(f"set_text: '{label}' ambiguous ({r.matches} matches) — use a more specific label")
    device = _device()
    device.shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
    time.sleep(0.4)
    # The lookup tree predates the tap, so the field is read by its bounds
    # there rather than by the focus flag; clear_focused_edittext falls back to
    # a fresh dump when the field is not in that tree.
    dev.clear_focused_edittext(device, xml=xml, bounds=r.bounds)
    try:
        res_ = te.enter_text(device, value, target=r)
    except (te.UnicodeEntryUnavailable, te.TextEntryError) as e:
        raise StepFailed(f"set_text: '{label}': {e}")
    hide_method = "none"
    if hide_keyboard:
        hide_result = dev.hide_keyboard(device)
        hide_method = hide_result.get("method", "unknown")
    return {"label": label, "value": value, "typing_path": res_["path"],
            "verified": res_["verified"], "note": res_["note"], "field": r.bounds,
            "hide_method": hide_method, "tiebreak": r.tiebreak}


def _scroll_to(label: str, direction: str = "down", max_scrolls: int = 8,
               tap: bool = False) -> dict:
    xml = _snapshot()
    r = res.resolve(label, strict=True, xml_str=xml)
    _check_readable(r)
    scrolls = 0
    reached_end = False
    if not r.found:
        viewport = get_viewport()  # one read for the whole scroll, not per swipe
        stable = 0
        for _ in range(max_scrolls):
            post: list = []
            # The tree from the last resolve is the pre-swipe state, and the
            # post-swipe tree is the next resolve's input: nothing moves between.
            scroll_result = analysis.perform_scroll(
                direction=direction, pre_xml=xml, viewport=viewport, post_xml_out=post)
            scrolls += 1
            before, xml = xml, (post[0] if post else None)
            r = res.resolve(label, strict=True, xml_str=xml)
            _check_readable(r)
            if r.found:
                break
            # End of list: two consecutive swipes that changed nothing. A viewport
            # swipe has no container signature, so the trees themselves are
            # compared; perform_scroll's flags count as movement too.
            can_more = scroll_result.get("canScrollMore") or {}
            moved = (bool(scroll_result.get("contentMoved"))
                     or bool(can_more.get(direction))
                     or (before is not None and xml is not None and before != xml))
            if moved:
                stable = 0
            else:
                stable += 1
                if stable >= 2:
                    reached_end = True
                    break
    if not r.found:
        raise StepFailed(f"scroll_to: '{label}' not found after {scrolls} scrolls"
                         f" (reached_end={reached_end})")
    if r.ambiguous:
        raise StepFailed(f"scroll_to: '{label}' ambiguous ({r.matches} matches)")
    tapped = False
    if tap:
        _device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
        tapped = True
    return {"label": label, "x": r.x, "y": r.y, "scrolls": scrolls, "tapped": tapped,
            "tiebreak": r.tiebreak}


def _tap_xy(x: int, y: int) -> dict:
    _device().shell(f"input tap {int(x)} {int(y)}", timeout=config.SHELL_TIMEOUT_FAST)
    return {"x": int(x), "y": int(y)}


def _long_press(label, x, y, duration_ms: int = 1000) -> dict:
    """Press and hold an element (by label) or a point (x, y)."""
    tiebreak = None
    if label:
        r = res.resolve(label, strict=True)
        _check_readable(r)
        if not r.found:
            raise StepFailed(f"long_press: '{label}' not found ({r.reason})")
        if r.ambiguous:
            raise StepFailed(f"long_press: '{label}' ambiguous ({r.matches} matches)"
                             " — use a more specific label")
        x, y, tiebreak = r.x, r.y, r.tiebreak
        target = f"'{label}'"
    else:
        target = f"({x},{y})"
    _device().shell(f"input swipe {int(x)} {int(y)} {int(x)} {int(y)} {duration_ms}",
                    timeout=config.SHELL_TIMEOUT_NORMAL)
    return {"target": target, "x": x, "y": y, "duration_ms": duration_ms,
            "tiebreak": tiebreak}


def _swipe(cfg: dict) -> dict:
    """Swipe between two points, or in a direction across the screen.

    ``direction`` is the way the FINGER moves (``left`` = a carousel advances),
    the opposite of ``scroll`` where ``direction`` is the way the content goes.
    """
    dur = int(cfg.get("duration_ms", 300))
    if all(k in cfg for k in ("x1", "y1", "x2", "y2")):
        x1, y1, x2, y2 = (int(cfg[k]) for k in ("x1", "y1", "x2", "y2"))
    else:
        vp = get_viewport()
        vx, vy = vp.get("x", 0), vp.get("y", 0)
        w, h = vp.get("w", 1080), vp.get("h", 1920)
        cx, cy = vx + w // 2, vy + h // 2
        frac = float(cfg.get("percentage", 0.5))
        dx = {"left": -1, "right": 1}.get(cfg["direction"], 0) * int(w * frac / 2)
        dy = {"up": -1, "down": 1}.get(cfg["direction"], 0) * int(h * frac / 2)
        x1, y1, x2, y2 = cx - dx, cy - dy, cx + dx, cy + dy
    _device().shell(f"input swipe {x1} {y1} {x2} {y2} {dur}",
                    timeout=config.SHELL_TIMEOUT_NORMAL)
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration_ms": dur}


def _touch_device(device) -> tuple[str, int, int]:
    """(event node, max X, max Y) of the multi-touch screen, from `getevent -p`."""
    out = device.shell("getevent -p", timeout=config.SHELL_TIMEOUT_NORMAL)
    for block in re.split(r"(?=add device \d+:)", out):
        m = re.match(r"add device \d+: (\S+)", block)
        mx = re.search(r"0035\s*:.*?max (\d+)", block)
        my = re.search(r"0036\s*:.*?max (\d+)", block)
        if m and mx and my:
            return m.group(1), int(mx.group(1)), int(my.group(1))
    raise StepFailed("pinch: no multi-touch input device found on this device")


_SENDEVENT_ERR = re.compile(r"permission denied|not permitted|no such file|inaccessible|not found|invalid", re.I)


def _pinch(cfg: dict) -> dict:
    """Two-finger pinch. ``direction: out`` spreads the fingers (zoom in),
    ``in`` brings them together (zoom out). Needs multi-touch event injection,
    which plain ``input`` lacks, so it writes raw events with ``sendevent``."""
    direction = cfg.get("direction", "out")
    if direction not in ("in", "out"):
        raise StepFailed("pinch: direction must be 'in' or 'out'")
    vp = get_viewport()
    w, h = vp.get("w", 1080), vp.get("h", 1920)
    cx = int(cfg.get("x", vp.get("x", 0) + w // 2))
    cy = int(cfg.get("y", vp.get("y", 0) + h // 2))
    span = int(min(w, h) * float(cfg.get("percentage", 0.5)) / 2)  # per-finger travel
    near, far = max(span // 5, 10), span
    r0, r1 = (near, far) if direction == "out" else (far, near)
    dur = int(cfg.get("duration_ms", 400))
    steps = max(int(cfg.get("steps", 10)), 2)
    device = _device()
    node, max_x, max_y = _touch_device(device)
    sx, sy = max_x / max(w, 1), max_y / max(h, 1)

    def ev(t, c, v):
        return f"sendevent {node} {t} {c} {v}"

    def pos(slot, x, y):
        return [ev(3, 47, slot), ev(3, 53, int(x * sx)), ev(3, 54, int(y * sy))]

    down = [ev(3, 47, 0), ev(3, 57, 100), ev(3, 47, 1), ev(3, 57, 101), ev(1, 330, 1)]
    up = [ev(3, 47, 0), ev(3, 57, 4294967295), ev(3, 47, 1), ev(3, 57, 4294967295),
          ev(1, 330, 0), ev(0, 0, 0)]
    frames = []
    for i in range(steps + 1):
        r = r0 + (r1 - r0) * i / steps
        frames.append(pos(0, cx - r, cy) + pos(1, cx + r, cy) + [ev(0, 0, 0)])
    gap = f"sleep {dur / 1000 / (steps + 1):.3f}"
    script = "; ".join(down + ["; ".join(f) + "; " + gap for f in frames] + up)
    timeout = config.SHELL_TIMEOUT_NORMAL + int(dur / 1000)
    out = device.shell(script, timeout=timeout) or ""
    if _SENDEVENT_ERR.search(out):
        # The shell user often may not write /dev/input (SELinux); a rootable
        # build (emulator, userdebug) can via `su`.
        out = device.shell(f"su 0 sh -c '{script}'", timeout=timeout) or ""
        if _SENDEVENT_ERR.search(out):
            raise StepFailed("pinch: sendevent failed (root needed to inject "
                             f"multi-touch on this device): {out.strip()[:200]}")
    return {"direction": direction, "x": cx, "y": cy, "from": 2 * r0, "to": 2 * r1}


def _scroll(cfg: dict) -> dict:
    direction = cfg.get("direction", "down")
    result = analysis.perform_scroll(
        direction=direction, container_bounds=cfg.get("container"),
        percentage=float(cfg.get("percentage", 0.85)),
        speed=cfg.get("speed", "normal"), anchor=cfg.get("anchor", "center"))
    if result.get("error"):
        raise StepFailed(f"scroll: {result['error']}")
    return {"direction": direction}


def _scroll_to_end(direction: str = "down", max_scrolls: int = 15) -> dict:
    """Scroll until two swipes in a row change nothing (or max_scrolls)."""
    xml = _snapshot()
    viewport = get_viewport()
    scrolls = stable = 0
    reached_end = False
    for _ in range(max_scrolls):
        post: list = []
        result = analysis.perform_scroll(direction=direction, pre_xml=xml,
                                         viewport=viewport, post_xml_out=post)
        if result.get("error"):
            raise StepFailed(f"scroll_to_end: {result['error']}")
        scrolls += 1
        before, xml = xml, (post[0] if post else None)
        # canScrollMore is a heuristic that stays true at the end of a list, so
        # only observed movement (or a changed tree) counts as progress.
        moved = (bool(result.get("contentMoved"))
                 or (before is not None and xml is not None and before != xml))
        stable = 0 if moved else stable + 1
        if stable >= 2:
            reached_end = True
            break
    return {"direction": direction, "scrolls": scrolls, "reached_end": reached_end}


def _wait_until(cond: dict, timeout_s: float = 15, ctx: FlowContext | None = None) -> dict:
    ctx = ctx if ctx is not None else FlowContext()
    deadline = time.time() + timeout_s
    last_detail = ""
    while time.time() < deadline:
        ok, detail = evaluate_condition(cond, ctx)
        last_detail = detail
        if ok:
            return {"condition": cond, "detail": detail, "elapsed_s": round(timeout_s - (deadline - time.time()), 2)}
        time.sleep(0.8)
    raise StepFailed(f"wait_until: timed out after {timeout_s}s — {last_detail}")


def _capture(var: str, label: str, attr: str = "text") -> dict:
    r = res.resolve(label, strict=True)
    _check_readable(r)
    if not r.found:
        raise StepFailed(f"capture: '{label}' not found ({r.reason})")
    if r.ambiguous:
        raise StepFailed(f"capture: '{label}' ambiguous ({r.matches} matches)")
    value = r.text if attr == "text" else r.desc
    return {"var": var, "value": value or "", "label": label,
            "tiebreak": r.tiebreak}


def _assert(cond: dict, ctx: FlowContext) -> dict:
    ok, detail = evaluate_condition(cond, ctx)
    if not ok:
        raise StepFailed(f"assert failed: {detail}")
    return {"condition": cond, "detail": detail}


def _screenshot(to: str, artifacts_dir: Path) -> dict:
    png = sc.capture_screenshot()
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    path = artifacts_dir / to
    path.write_bytes(png)
    return {"path": str(path), "bytes": len(png)}


def _launch(package: str, stop_first: bool = False, clear_data: bool = False) -> dict:
    """The `launch` step: the same code as the `app` tool (see tools.launch_package)."""
    from ..tools import launch_package
    d = launch_package(package, stop_first=stop_first, clear_data=clear_data)
    if d.get("status") != "ok":
        detail = d.get("current_activity") or ""
        if d.get("status") == "no_launcher":
            raise StepFailed(f"launch: '{package}' has no launcher activity")
        raise StepFailed(f"launch: '{package}' did not come up ({d.get('status')}"
                         + (f", foreground {detail}" if detail else "") + ")")
    return d


def _press_key(key: str) -> dict:
    if key.isdigit():
        code = int(key)
    else:
        code = config.KEYCODES.get(key.upper())
        if code is None:
            raise StepFailed(f"press_key: unknown key '{key}'")
    _device().shell(f"input keyevent {code}", timeout=config.SHELL_TIMEOUT_FAST)
    return {"key": key, "code": code}
