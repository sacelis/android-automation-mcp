from __future__ import annotations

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
