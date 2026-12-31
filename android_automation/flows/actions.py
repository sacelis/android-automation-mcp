from __future__ import annotations

import base64
import json
import re
import shlex
import time
import uuid
from pathlib import Path

from .. import device as dev
from .. import config
from .. import text_entry as te
from .. import resolver as res
from .. import analysis as analysis
from .. import screenshot as sc
from ..device_errors import DeviceUnreachable, is_device_unreachable
from ..view_tree import get_view_xml
from ..window import get_display, get_viewport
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


# `index` (see resolver.normalize_index) picks one of several label matches.
# It counts only the matches on the screen being read: a scroll_to that
# passes the label on an earlier screen never reaches a later one.


def _out_of_range(what: str, label: str, index: int, r) -> StepFailed:
    return StepFailed(f"{what}: '{label}' index {index} out of range: "
                      f"only {r.matches} match(es) on screen")


def _failed_on(message: str, r) -> StepFailed:
    """A lookup failure that keeps the tree it was judged on. Only for failures
    raised before any input was sent, so that tree is still the last screen read."""
    exc = StepFailed(message)
    exc.screen_tree = getattr(r, "tree", "") or None
    return exc


def _tap_label(label: str, settle: bool = True, index=None) -> dict:
    index = res.normalize_index(index)
    r = res.resolve(label, strict=True, index=index)
    _check_readable(r)
    if getattr(r, "out_of_range", False):
        raise _out_of_range("tap", label, index, r)
    if not r.found:
        raise _failed_on(f"tap: '{label}' not found ({r.reason})", r)
    if r.ambiguous:
        raise _failed_on(f"tap: '{label}' ambiguous ({r.matches} matches) — {res.ambiguity_hint(r)}", r)
    _device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
    if settle:
        time.sleep(SETTLE_S)
    out = {"label": label, "x": r.x, "y": r.y, "bounds": r.bounds,
           "tiebreak": r.tiebreak}
    if index is not None:
        out["index"] = index
    return out


def _tap_any(labels: list[str], settle: bool = True, index=None) -> dict:
    """Tap the first label that resolves uniquely (or to the index-th match).

    A label with fewer matches than `index` is skipped, like an ambiguous one.
    """
    index = res.normalize_index(index)
    tried = []
    for label in labels:
        r = res.resolve(label, strict=True, index=index)
        _check_readable(r)
        tried.append(label)
        if r.found and not r.ambiguous:
            _device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
            if settle:
                time.sleep(SETTLE_S)
            out = {"label": label, "x": r.x, "y": r.y, "tried": tried,
                   "tiebreak": r.tiebreak}
            if index is not None:
                out["index"] = index
            return out
    raise _failed_on(f"tap_any: none of {labels} resolved uniquely (tried: {tried})"
                     + (f" with index {index}" if index is not None else ""),
                     r if tried else None)


def _set_text(label: str, value: str, hide_keyboard: bool = True, index=None) -> dict:
    index = res.normalize_index(index)
    xml = _snapshot()
    r = res.resolve_text_field(label, xml_str=xml, strict=True, index=index)
    _check_readable(r)
    if getattr(r, "out_of_range", False):
        raise _out_of_range("set_text", label, index, r)
    if not r.found:
        raise StepFailed(f"set_text: editable field '{label}' not found ({r.reason})")
    if r.ambiguous:
        raise StepFailed(f"set_text: '{label}' ambiguous ({r.matches} matches) — {res.ambiguity_hint(r)}")
    device = _device()
    device.shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
    time.sleep(0.4)
    # The lookup tree predates the tap, so the field is read by its bounds
    # there rather than by the focus flag; clear_focused_edittext falls back to
    # a fresh dump when the field is not in that tree.
    # ASCII text: leftovers are looked for in the read-back after typing, which
    # saves a dump. Clearing only, or the IME path, re-reads right away.
    reread = not value or bool(te.non_ascii_chars(value))
    old = dev.clear_focused_edittext(device, xml=xml, bounds=r.bounds, verify=reread)
    try:
        res_ = te.enter_text(device, value, target=r,
                             cleared_unverified=bool(old) and not reread)
    except (te.UnicodeEntryUnavailable, te.TextEntryError) as e:
        raise StepFailed(f"set_text: '{label}': {e}")
    hide_method = "none"
    if hide_keyboard:
        hide_result = dev.hide_keyboard(device)
        hide_method = hide_result.get("method", "unknown")
    out = {"label": label, "value": value, "typing_path": res_["path"],
           "verified": res_["verified"], "note": res_["note"], "field": r.bounds,
           "hide_method": hide_method, "tiebreak": r.tiebreak}
    if index is not None:
        out["index"] = index
    return out


def _scroll_to(label: str, direction: str = "down", max_scrolls: int = 8,
               tap: bool = False, index=None) -> dict:
    """Scroll until the label shows. Stops at the first screen where the label
    appears, or where it is out of range for `index` (too few matches there)."""
    index = res.normalize_index(index)
    xml = _snapshot()
    r = res.resolve(label, strict=True, xml_str=xml, index=index)
    _check_readable(r)
    scrolls = 0
    reached_end = False
    if not (r.found or getattr(r, "out_of_range", False)):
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
            r = res.resolve(label, strict=True, xml_str=xml, index=index)
            _check_readable(r)
            if r.found or getattr(r, "out_of_range", False):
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
    if getattr(r, "out_of_range", False):
        raise _out_of_range("scroll_to", label, index, r)
    if not r.found:
        raise StepFailed(f"scroll_to: '{label}' not found after {scrolls} scrolls"
                         f" (reached_end={reached_end})")
    if r.ambiguous:
        raise StepFailed(f"scroll_to: '{label}' ambiguous ({r.matches} matches) — "
                         f"{res.ambiguity_hint(r)}")
    tapped = False
    if tap:
        _device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
        tapped = True
    out = {"label": label, "x": r.x, "y": r.y, "scrolls": scrolls, "tapped": tapped,
           "tiebreak": r.tiebreak}
    if index is not None:
        out["index"] = index
    return out


def _tap_xy(x: int, y: int) -> dict:
    _device().shell(f"input tap {int(x)} {int(y)}", timeout=config.SHELL_TIMEOUT_FAST)
    return {"x": int(x), "y": int(y)}


def _long_press(label, x, y, duration_ms: int = 1000, index=None) -> dict:
    """Press and hold an element (by label) or a point (x, y)."""
    index = res.normalize_index(index)
    tiebreak = None
    if label:
        r = res.resolve(label, strict=True, index=index)
        _check_readable(r)
        if getattr(r, "out_of_range", False):
            raise _out_of_range("long_press", label, index, r)
        if not r.found:
            raise _failed_on(f"long_press: '{label}' not found ({r.reason})", r)
        if r.ambiguous:
            raise _failed_on(f"long_press: '{label}' ambiguous ({r.matches} matches)"
                             f" — {res.ambiguity_hint(r)}", r)
        x, y, tiebreak = r.x, r.y, r.tiebreak
        target = f"'{label}'"
    else:
        if index is not None:
            raise StepFailed("long_press: 'index' needs a 'label'")
        target = f"({x},{y})"
    _device().shell(f"input swipe {int(x)} {int(y)} {int(x)} {int(y)} {duration_ms}",
                    timeout=config.SHELL_TIMEOUT_NORMAL)
    out = {"target": target, "x": x, "y": y, "duration_ms": duration_ms,
           "tiebreak": tiebreak}
    if index is not None:
        out["index"] = index
    return out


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


def _uinput_script(name: str, w: int, h: int, frames: list, gap_ms: int) -> str:
    """The JSON command stream for ``uinput``: a virtual 2-slot touchscreen
    whose axes (``w`` x ``h``) are display pixels in the natural orientation, one inject per frame, then release; the device goes away when uinput exits."""
    ev = {"EV_SYN": 0, "EV_KEY": 1, "EV_ABS": 3}
    code = {"SYN_REPORT": 0, "BTN_TOUCH": 330, "ABS_MT_SLOT": 47,
            "ABS_MT_TRACKING_ID": 57, "ABS_MT_POSITION_X": 53, "ABS_MT_POSITION_Y": 54}

    def inj(*triples):
        flat = [n for t, c, v in triples for n in (ev[t], code[c], v)]
        return {"id": 1, "command": "inject", "events": flat}

    def finger(slot, x, y):
        return [("EV_ABS", "ABS_MT_SLOT", slot), ("EV_ABS", "ABS_MT_POSITION_X", int(x)),
                ("EV_ABS", "ABS_MT_POSITION_Y", int(y))]

    def absinfo(c, mx):
        return {"code": c, "info": {"value": 0, "minimum": 0, "maximum": mx,
                                    "fuzz": 0, "flat": 0, "resolution": 0}}

    cmds = [{
        "id": 1, "command": "register", "name": name, "vid": 0x18d1, "pid": 0x4e11,
        "bus": "USB",
        # API 34's uinput takes numeric control codes and event/key/abs/prop
        # numbers (UI_SET_EVBIT=100, KEYBIT=101, ABSBIT=103, PROPBIT=110);
        # symbolic names only arrived later.
        "configuration": [
            {"type": 100, "data": [ev["EV_KEY"], ev["EV_ABS"], ev["EV_SYN"]]},
            {"type": 101, "data": [code["BTN_TOUCH"]]},
            {"type": 103, "data": [code["ABS_MT_SLOT"], code["ABS_MT_TRACKING_ID"],
                                   code["ABS_MT_POSITION_X"], code["ABS_MT_POSITION_Y"]]},
            {"type": 110, "data": [1]}],  # INPUT_PROP_DIRECT
        "abs_info": [absinfo(code["ABS_MT_SLOT"], 1), absinfo(code["ABS_MT_TRACKING_ID"], 65535),
                     absinfo(code["ABS_MT_POSITION_X"], w - 1),
                     absinfo(code["ABS_MT_POSITION_Y"], h - 1)]},
        {"id": 1, "command": "delay", "duration": 500}]
    (x0a, y0a), (x0b, y0b) = frames[0]
    cmds.append(inj(("EV_ABS", "ABS_MT_SLOT", 0), ("EV_ABS", "ABS_MT_TRACKING_ID", 1),
                    ("EV_ABS", "ABS_MT_POSITION_X", x0a), ("EV_ABS", "ABS_MT_POSITION_Y", y0a),
                    ("EV_ABS", "ABS_MT_SLOT", 1), ("EV_ABS", "ABS_MT_TRACKING_ID", 2),
                    ("EV_ABS", "ABS_MT_POSITION_X", x0b), ("EV_ABS", "ABS_MT_POSITION_Y", y0b),
                    ("EV_KEY", "BTN_TOUCH", 1), ("EV_SYN", "SYN_REPORT", 0)))
    for a, b in frames[1:]:
        cmds.append({"id": 1, "command": "delay", "duration": gap_ms})
        cmds.append(inj(*finger(0, *a), *finger(1, *b), ("EV_SYN", "SYN_REPORT", 0)))
    cmds.append(inj(("EV_ABS", "ABS_MT_SLOT", 0), ("EV_ABS", "ABS_MT_TRACKING_ID", -1),
                    ("EV_ABS", "ABS_MT_SLOT", 1), ("EV_ABS", "ABS_MT_TRACKING_ID", -1),
                    ("EV_KEY", "BTN_TOUCH", 0), ("EV_SYN", "SYN_REPORT", 0)))
    # No `unregister` on API 34: the device is destroyed when uinput exits.
    cmds.append({"id": 1, "command": "delay", "duration": 300})
    return "\n".join(json.dumps(c) for c in cmds) + "\n"


def _to_natural(x: int, y: int, display: dict) -> tuple[int, int]:
    """A screen point (as in screenshots) in the display's natural orientation,
    which is what a direct-touch device reports."""
    w, h, rotation = display["w"], display["h"], display["rotation"]
    if rotation == 90:
        return h - 1 - y, x
    if rotation == 180:
        return w - 1 - x, h - 1 - y
    if rotation == 270:
        return y, w - 1 - x
    return x, y


def _pinch(cfg: dict) -> dict:
    """Two-finger pinch. ``direction: out`` spreads the fingers (zoom in),
    ``in`` brings them together (zoom out). Plain ``input`` has no multi-touch,
    so this registers a virtual touchscreen with Android's ``uinput`` command
    (no root), drives two slots through it, and removes it again."""
    direction = cfg.get("direction", "out")
    if direction not in ("in", "out"):
        raise StepFailed("pinch: direction must be 'in' or 'out'")
    display = get_display()
    if display is None:
        raise StepFailed("pinch: could not read the display size")
    w, h = display["w"], display["h"]
    vp = get_viewport()  # only for the default centre: the middle of the app area
    cx = int(cfg.get("x", vp.get("x", 0) + vp.get("w", w) // 2))
    cy = int(cfg.get("y", vp.get("y", 0) + vp.get("h", h) // 2))
    span = int(min(w, h) * float(cfg.get("percentage", 0.5)) / 2)  # per-finger travel
    near, far = max(span // 5, 10), span
    r0, r1 = (near, far) if direction == "out" else (far, near)
    dur = int(cfg.get("duration_ms", 400))
    steps = max(int(cfg.get("steps", 10)), 2)
    frames = []
    for i in range(steps + 1):
        r = r0 + (r1 - r0) * i / steps
        frames.append((_to_natural(int(cx - r), cy, display),
                       _to_natural(int(cx + r), cy, display)))
    gap_ms = max(dur // steps, 1)
    # Unique per run, so a device left by a failed run cannot collide.
    name = f"aamcp-pinch-{uuid.uuid4().hex[:8]}"
    natural = (h, w) if display["rotation"] in (90, 270) else (w, h)
    script = _uinput_script(name, *natural, frames, gap_ms)
    path = f"/data/local/tmp/{name}.json"
    b64 = base64.b64encode(script.encode()).decode()
    device = _device()
    timeout = config.SHELL_TIMEOUT_NORMAL + int((dur + 1000) / 1000) + 2
    try:
        device.shell(f"echo {b64} | base64 -d > {path}", timeout=config.SHELL_TIMEOUT_NORMAL)
        out = device.shell(f"uinput {path} 2>&1; echo uinput-rc=$?", timeout=timeout) or ""
    except Exception as e:
        raise StepFailed(f"pinch: uinput failed: {str(e)[:200]}")
    finally:
        # The process exiting closes /dev/uinput, which destroys the virtual
        # device even when the script died before `unregister`.
        try:
            device.shell(f"rm -f {path}", timeout=config.SHELL_TIMEOUT_FAST)
        except Exception:
            pass
    if "uinput-rc=0" not in out:
        detail = out.replace("uinput-rc=", "exit ").strip()[:200]
        raise StepFailed("pinch: uinput unavailable or failed (needs the `uinput` "
                         f"command, Android 12+): {detail}")
    return {"direction": direction, "x": cx, "y": cy, "from": 2 * r0, "to": 2 * r1}


# `am start` error output; its exit code is not a reliable signal.
_AM_ERROR_RE = re.compile(
    r"(?im)^.*(?:unable to resolve|^\s*Error[ :]|^[\w.$]*(?:Exception|Error):"
    r"|Exception occurred|Security exception).*$")


def mask_uri(uri: str) -> str:
    """``uri`` with its query and fragment hidden, for anything that is reported."""
    base, hash_sep, fragment = str(uri).partition("#")
    base, query_sep, query = base.partition("?")
    return (base + ("?***" if query else query_sep)
            + ("#***" if fragment else hash_sep))


def _open_link(uri: str, package: str | None = None) -> dict:
    """Send a VIEW intent for ``uri`` (a deeplink), optionally to one package."""
    uri = str(uri or "").strip()
    if not uri:
        raise StepFailed("open_link: 'uri' is empty")
    cmd = f"am start -W -a android.intent.action.VIEW -d {shlex.quote(uri)}"
    if package:
        cmd += f" {shlex.quote(str(package))}"
    # -W waits for the launch to draw, which a cold start makes slow.
    try:
        out = _device().shell(f"{cmd} 2>&1", timeout=3 * config.SHELL_TIMEOUT_NORMAL) or ""
    except Exception as e:
        # The message can quote the command, and so the whole link: drop it.
        kind = DeviceUnreachable if is_device_unreachable(e) else StepFailed
        raise kind(f"open_link: am start did not run ({type(e).__name__})") from None
    error = _AM_ERROR_RE.search(out)
    if error:
        if "unable to resolve" in out.lower():
            raise StepFailed("open_link: nothing handles the link"
                             + (f" in '{package}'" if package else "")
                             + " (unable to resolve intent)")
        # The intent is echoed with its data, which can carry tokens.
        line = re.sub(r"dat=\S+", "dat=...", error.group(0).replace(uri, "..."))
        for secret in re.split(r"[?#]", uri)[1:]:  # echoed without the rest of the link
            if len(secret) >= 3:
                line = line.replace(secret, "***")
        raise StepFailed(f"open_link: {line.strip()[:160]}")
    activity = re.search(r"(?m)^Activity:\s*(\S+)", out)
    return {"activity": activity.group(1) if activity else "started"}


# `logcat -v epoch`: seconds.millis, pid, tid, level, "tag: message".
_LOG_LINE_RE = re.compile(r"^\s*(\d+\.\d+)\s+(\d+)\s+\d+\s+[VDIWEFA]\s+(.*)$")
LOG_POLL_S = 0.8


def _device_time() -> str | None:
    """The device clock as ``seconds.millis`` (what ``logcat -t`` takes), or None."""
    try:
        out = _device().shell("date +%s.%N", timeout=config.SHELL_TIMEOUT_FAST)
    except Exception:
        return None
    m = re.match(r"\s*(\d+)(?:\.(\d{3}))?", out or "")
    return f"{m.group(1)}.{m.group(2) or '000'}" if m else None


def _assert_log(cfg: dict, since: str | None) -> dict:
    """Wait for a logcat line matching ``pattern``, logged at or after ``since``.

    The buffer is never cleared. Matched lines can hold tokens, so only their
    count leaves this function.
    """
    pattern = str(cfg["pattern"])
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise StepFailed(f"assert_log: bad regex /{pattern}/: {e}")
    if not since:
        raise StepFailed("assert_log: could not read the device time at flow start")
    tag, package = cfg.get("tag"), cfg.get("package")
    timeout_s = float(cfg.get("timeout_s", 10))
    device = _device()
    pids: set = set()   # every pid the package had while waiting (it may restart)
    deadline = time.monotonic() + timeout_s
    while True:
        if package:
            pids.update((device.shell(f"pidof {shlex.quote(str(package))}",
                                      timeout=config.SHELL_TIMEOUT_FAST) or "").split())
        out = device.shell(f"logcat -d -v epoch -t {since}",
                           timeout=config.SHELL_TIMEOUT_NORMAL) or ""
        count = 0
        for line in out.splitlines():
            m = _LOG_LINE_RE.match(line)
            if not m or float(m.group(1)) < float(since):
                continue
            if package and m.group(2) not in pids:
                continue
            line_tag, _, message = m.group(3).partition(": ")
            line_tag = line_tag.rstrip()
            if tag and line_tag != str(tag):
                continue
            if rx.search(f"{line_tag}: {message}"):
                count += 1
        if count:
            return {"matches": count, "pattern": pattern}
        if time.monotonic() >= deadline:
            hint = f" (package '{package}' is not running)" if package and not pids else ""
            raise StepFailed(f"assert_log: 0 lines matched /{pattern}/ "
                             f"within {timeout_s:g}s{hint}")
        time.sleep(LOG_POLL_S)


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


def _capture(var: str, label: str, attr: str = "text", index=None) -> dict:
    index = res.normalize_index(index)
    r = res.resolve(label, strict=True, index=index)
    _check_readable(r)
    if getattr(r, "out_of_range", False):
        raise _out_of_range("capture", label, index, r)
    if not r.found:
        raise StepFailed(f"capture: '{label}' not found ({r.reason})")
    if r.ambiguous:
        raise StepFailed(f"capture: '{label}' ambiguous ({r.matches} matches) — "
                         f"{res.ambiguity_hint(r)}")
    value = r.text if attr == "text" else r.desc
    out = {"var": var, "value": value or "", "label": label,
           "tiebreak": r.tiebreak}
    if index is not None:
        out["index"] = index
    return out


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
