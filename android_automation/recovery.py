"""Self-healing recovery — context, actions, and fallback dispatch.

Two-layer resilience for flows:
1. Automatic fallbacks (scroll_to, tap_any, press_key, wait) — handle ~80%
2. AI recovery callback — handles the remaining 20% when fallbacks fail

Design philosophy: AI-first, not screenshot-first.
RecoveryContext provides text-based context (UI tree, activity, screen description).
Screenshots are last resort — only via get_recovery_screenshot tool.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable


def _bounds_center(bounds: str) -> tuple[int, int]:
    """Return the center point of a uiautomator bounds string."""
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds or "")
    if not m:
        return (0, 0)
    return ((int(m[1]) + int(m[3])) // 2, (int(m[2]) + int(m[4])) // 2)


def _naf_anchor_center(bounds: str, others: list) -> str:
    """Anchor an unlabeled NAF node to its nearest labeled sibling.

    `others` is a list of (label, center_x, center_y) for labeled nodes.
    Returns a string like `at 130,2057 (left of "Pay it now")`.
    """
    cx, cy = _bounds_center(bounds)
    base = f"at {cx},{cy}"
    if not others:
        return base
    nearest = min(others, key=lambda o: (o[1] - cx) ** 2 + (o[2] - cy) ** 2)
    label, ox, oy = nearest
    dx, dy = ox - cx, oy - cy
    if abs(dx) > abs(dy) * 1.5:
        rel = "left of" if dx < 0 else "right of"
    elif abs(dy) > abs(dx) * 1.5:
        rel = "above" if dy < 0 else "below"
    else:
        rel = "near"
    return f'{base} ({rel} "{label}")'


@dataclass
class RecoveryContext:
    """Context returned when a step fails and fallbacks are exhausted.

    Text-first design: UI tree, activity, and screen description provide
    enough info for most AI models to diagnose the situation.
    """
    failed_action: str = ""
    failed_label: str = ""
    error: str = ""
    fallbacks_tried: list[str] = field(default_factory=list)
    ui_tree: str = ""
    current_activity: str = ""
    screen_description: str = ""
    failed_step_index: int = -1  # set by engine when needs_recovery
    # Extended fields for the return-control handoff (populated by the
    # runner/engine when they know more than the bare failure).
    step_goal: str = ""
    step_hint: str = ""
    element: dict = field(default_factory=dict)   # {ref,label,search_type,search_value}
    remaining_steps: list[str] = field(default_factory=list)
    prior_attempts: list[dict] = field(default_factory=list)
    # On-screen labels closest to failed_label (helps tell "the test's label is
    # wrong" from "the app changed"). Serialized only when non-empty.
    similar_labels: list[str] = field(default_factory=list)
    # True when the caller is the flow engine: labels then use strict matching
    # (exact / contains: / regex:) and an unreadable screen is a failure.
    # Interactive tools leave this False (lenient).
    strict: bool = False
    # Short how-to-fix note, set when the failure was an ambiguous match
    # (tells the AI to pass `index`). Serialized only when non-empty.
    hint: str = ""

    def to_dict(self) -> dict:
        return {
            "failed_action": self.failed_action,
            "failed_label": self.failed_label,
            "error": self.error,
            "fallbacks_tried": self.fallbacks_tried,
            "ui_tree": self.ui_tree,
            "current_activity": self.current_activity,
            "screen_description": self.screen_description,
            "failed_step_index": self.failed_step_index,
            "step_goal": self.step_goal,
            "step_hint": self.step_hint,
            "element": self.element,
            "remaining_steps": self.remaining_steps,
            "prior_attempts": self.prior_attempts,
            **({"similar_labels": self.similar_labels} if self.similar_labels else {}),
            **({"hint": self.hint} if self.hint else {}),
        }


@dataclass
class RecoveryAction:
    """Action the AI sends back to resume execution after analyzing recovery context."""
    action: str = ""          # tap, scroll_to, set_text, press_key, tap_any, swipe, wait, skip
    params: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"action": self.action, "params": self.params}


# ---------------------------------------------------------------------------
# Fallback definitions — each maps a fallback type to an executor function
# ---------------------------------------------------------------------------

def _raise_if_unreadable(r, strict: bool) -> None:
    if strict and getattr(r, "unreadable", False):
        from .flows.errors import ScreenUnreadable
        raise ScreenUnreadable(r.reason)


def _fallback_scroll_to(label: str, ctx: RecoveryContext, **kw) -> None:
    """Scroll until label appears, then optionally tap."""
    from . import resolver as res
    from . import analysis as analysis
    direction = kw.get("direction", "down")
    max_scrolls = kw.get("max_scrolls", 8)
    should_tap = kw.get("tap", False)
    index = res.normalize_index(kw.get("index"))  # InvalidIndex -> fallback failed

    strict = ctx.strict
    try:
        xml = res.get_view_xml()
    except Exception:
        xml = None  # resolve reads again and reports an unreadable screen
    r = res.resolve(label, strict=strict, xml_str=xml, index=index)
    _raise_if_unreadable(r, strict)
    if r.found:
        return  # already visible
    if getattr(r, "out_of_range", False):
        _raise_out_of_range(label, index, r)  # nothing moved yet: nothing to undo

    moved = 0  # swipes that changed the screen: what a restore has to undo
    try:
        for _ in range(max_scrolls):
            post: list = []
            analysis.perform_scroll(direction=direction, pre_xml=xml, post_xml_out=post)
            before, xml = xml, (post[0] if post else None)
            if xml is None or xml != before:
                moved += 1  # unknown counts as moved: undo too much beats too little
            r = res.resolve(label, strict=strict, xml_str=xml, index=index)
            _raise_if_unreadable(r, strict)
            if r.found:
                if should_tap:
                    from . import device as dev
                    dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=5)
                return
            if getattr(r, "out_of_range", False):
                break  # the label is on screen with too few matches: stop scrolling now
    except Exception:
        _restore_scroll(direction, moved)
        raise

    _restore_scroll(direction, moved)
    if getattr(r, "out_of_range", False):
        _raise_out_of_range(label, index, r)
    from .flows.actions import StepFailed
    raise StepFailed(f"scroll_to fallback: '{label}' not found after {max_scrolls} scrolls")


def _raise_out_of_range(label: str, index: int | None, r) -> None:
    from .flows.actions import StepFailed
    raise StepFailed(
        f"scroll_to fallback: '{label}' index {index} out of range "
        f"({r.matches} match(es) on screen)")


_OPPOSITE = {"down": "up", "up": "down", "left": "right", "right": "left"}


def _restore_scroll(direction: str, moved: int) -> None:
    """Undo a failed search: a failed step leaves the screen as it found it (#12).

    A resume does not replay earlier steps, so the corrected step must meet the
    list where the failed one started. Best effort: a swipe error here must not
    hide the real failure.
    """
    from . import analysis as analysis
    back = _OPPOSITE.get(direction)
    for _ in range(moved if back else 0):
        try:
            analysis.perform_scroll(direction=back)
        except Exception:
            return


def _fallback_tap_any(labels: list, ctx: RecoveryContext, **kw) -> None:
    """Try tapping any of the labels."""
    from . import resolver as res
    from . import device as dev

    index = res.normalize_index(kw.get("index"))  # InvalidIndex -> fallback failed
    for label in labels:
        # A label with fewer matches than `index` is skipped, like an ambiguous one.
        r = res.resolve(label, strict=ctx.strict, index=index)
        _raise_if_unreadable(r, ctx.strict)
        if r.found and not r.ambiguous:
            dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=5)
            return

    from .flows.actions import StepFailed
    raise StepFailed(f"tap_any fallback: none of {labels} resolved")


def _fallback_press_key(key: str, ctx: RecoveryContext, **kw) -> None:
    """Press a key."""
    from . import device as dev
    from . import config

    if key.isdigit():
        code = int(key)
    else:
        code = config.KEYCODES.get(key.upper())
        if code is None:
            from .flows.actions import StepFailed
            raise StepFailed(f"press_key fallback: unknown key '{key}'")
    dev.get_device().shell(f"input keyevent {code}", timeout=5)


def _fallback_wait(seconds: float, ctx: RecoveryContext, **kw) -> None:
    """Wait for specified seconds."""
    import time
    time.sleep(seconds)


FALLBACK_EXECUTORS = {
    "scroll_to": _fallback_scroll_to,
    "tap_any": _fallback_tap_any,
    "press_key": _fallback_press_key,
    "wait": _fallback_wait,
}


# ---------------------------------------------------------------------------
# Derived fallbacks — self-healing without per-step authoring
# ---------------------------------------------------------------------------

# Actions that gain nothing from a retry.
_NO_FALLBACK_ACTIONS = frozenset({"wait", "log", "screenshot", "capture",
                                  "swipe", "pinch", "scroll", "scroll_to_end",
                                  # a retry would reopen the link / wait twice
                                  "open_link", "assert_log"})


def derive_fallbacks(action: str, cfg: dict | None) -> list[dict]:
    """Default fallbacks for a step that declared none.

    Authors should not have to guess the same two or three recovery moves for
    every step. The dominant failure per action is known, so derive it:

    - ``tap`` — the label exists but is off-screen: scroll it into view, then
      let the engine retry the tap.
    - ``tap_any`` — scroll each candidate into view in turn, then retry.

    A derived fallback never performs the action itself: the engine retries the
    primary action after a fallback succeeds, so a fallback that also tapped
    would tap twice. Explicit ``fallbacks:`` are the author's call.
    - ``set_text`` — the field is off-screen: scroll to it, then retype.
    - ``assert`` / ``wait_until`` — an animation had not settled: wait, retry.
    - ``scroll_to`` — the list was still loading: wait, retry.

    Explicit ``fallbacks:`` on the step always win; ``self_heal: false`` opts
    out. Nothing is derived for actions where a retry cannot help.
    """
    if action in _NO_FALLBACK_ACTIONS:
        return []

    cfg = cfg if isinstance(cfg, dict) else {}
    label = str(cfg.get("label") or "").strip()

    # An author's `index` picks which match to act on; the derived scroll must
    # search for the same one, so it is carried over when the step has one.
    index = {"index": cfg["index"]} if cfg.get("index") not in (None, "") else {}

    if action in ("tap", "long_press") and label:
        return [{"type": "scroll_to", "label": label, **index}]

    if action == "tap_any":
        labels = [str(x) for x in (cfg.get("labels") or []) if str(x).strip()]
        return [{"type": "scroll_to", "label": l, **index} for l in labels[:3]]

    if action == "set_text" and label:
        return [{"type": "scroll_to", "label": label, **index}]

    if action in ("assert", "wait_until", "scroll_to"):
        return [{"type": "wait", "seconds": 0.5}]

    return []


# ---------------------------------------------------------------------------
# Server-side recovery run records
# ---------------------------------------------------------------------------
#
# Trust model: the threat is a runaway AI loop, not a hostile client. All
# resumable state (vars, cumulative patches, history, iteration count) lives in
# a record the server creates on the first needs_recovery. The client sends back
# only the server-generated run_id; the engine never trusts client-sent vars,
# patches or counters. The registry is bounded (LRU): flooding it with new runs
# evicts the oldest, which then fail as an unknown run (see unknown_run_message).
# Records are in memory: a server restart expires every run.

import threading as _threading
import uuid as _uuid
from collections import OrderedDict as _OrderedDict

MAX_RECOVERY_ITERATIONS = 5          # default cap on resumes per recovery run
HARD_MAX_RECOVERY_ITERATIONS = 10    # a client-supplied max_iterations cannot exceed this
_MAX_TRACKED_RUNS = 256

_runs: "_OrderedDict[str, dict]" = _OrderedDict()
_runs_lock = _threading.Lock()


def effective_iteration_cap(requested: int | None) -> int:
    try:
        n = int(requested) if requested is not None else MAX_RECOVERY_ITERATIONS
    except (TypeError, ValueError):
        n = MAX_RECOVERY_ITERATIONS
    return max(1, min(n, HARD_MAX_RECOVERY_ITERATIONS))


def create_run(flow_name: str, cap: int) -> dict:
    """New run record with an unguessable server-generated id."""
    run = {"id": _uuid.uuid4().hex, "flow": flow_name, "cap": cap,
           "iteration": 0, "exhausted": False}
    with _runs_lock:
        _runs[run["id"]] = run
        while len(_runs) > _MAX_TRACKED_RUNS:
            _runs.popitem(last=False)
    return run


def get_run(run_id) -> dict | None:
    if not isinstance(run_id, str):
        return None
    with _runs_lock:
        run = _runs.get(run_id)
        if run is not None:
            _runs.move_to_end(run_id)
        return run


def claim_iteration(run_id, flow_name: str | None = None) -> tuple[bool, dict | None]:
    """Atomically check the iteration cap and claim one resume of ``run_id``.

    Returns ``(ok, record)``:
      - ``(False, None)``  the run is unknown, or ``flow_name`` does not match it;
      - ``(False, record)`` the cap is reached (``record["exhausted"]`` is set and
        stays set: re-sending the same context fails again);
      - ``(True, record)`` one iteration was claimed (``record["iteration"]`` +1).

    The check and the increment happen under one lock, so concurrent resumes of
    the same run cannot both pass the cap.
    """
    if not isinstance(run_id, str):
        return False, None
    with _runs_lock:
        run = _runs.get(run_id)
        if run is None or (flow_name is not None and run["flow"] != flow_name):
            return False, None
        _runs.move_to_end(run_id)
        if run["exhausted"] or run["iteration"] >= run["cap"]:
            run["exhausted"] = True
            return False, run
        run["iteration"] += 1
        return True, run


def unknown_run_message(run_id) -> str:
    """Why a resume could not find its run, and what the caller should do."""
    return (
        f"run_id '{run_id if run_id else ''}' not found: the server restarted, the run "
        f"expired (only the last {_MAX_TRACKED_RUNS} runs are kept), or it was started "
        "by another client/process. Recovery state is kept in this server's memory "
        "only; rerun the flow from the start."
    )


def drop_run(run_id: str) -> None:
    with _runs_lock:
        _runs.pop(run_id, None)


def resolve_resume_index(resume_from: int | None,
                         recovery_action: dict | None) -> int | None:
    """Where execution restarts after a recovery hand-off.

    ``skip`` means "this step is not recoverable, move past it" — so execution
    resumes at the NEXT step. Every other recovery action applies to the failed
    step itself, which is therefore retried at the same index.
    """
    if resume_from is None:
        return None
    try:
        index = int(resume_from)
    except (TypeError, ValueError):
        return None
    if recovery_action and str(recovery_action.get("action", "")).lower() == "skip":
        return index + 1
    return index


def execute_fallbacks(fallbacks: list[dict], ctx: RecoveryContext) -> list[str]:
    """Try each fallback in order. Returns list of fallback descriptions that were tried.

    Stops at the first successful fallback.
    """
    tried: list[str] = []
    for fb in fallbacks:
        fb_type = fb.get("type", "")
        executor = FALLBACK_EXECUTORS.get(fb_type)
        if not executor:
            tried.append(f"{fb_type}(unknown)")
            continue

        params = {k: v for k, v in fb.items() if k != "type"}
        desc = f"{fb_type}({params})"

        try:
            executor(ctx=ctx, **params)
            tried.append(f"{desc} -> ok")
            return tried  # success, stop
        except Exception as exc:
            tried.append(f"{desc} -> {exc}")
            continue

    return tried


def build_recovery_context(
    error: str,
    failed_action: str = "",
    failed_label: str = "",
    fallbacks_tried: list[str] | None = None,
) -> RecoveryContext:
    """Build a RecoveryContext with text-based screen context.

    Captures UI tree, activity, and screen description — NO screenshot.
    """
    from . import device as dev
    from . import view_tree as vt

    ui_tree = ""
    current_activity = ""
    screen_description = ""

    try:
        current_activity = dev.quick_activity()
    except Exception:
        pass

    similar: list[str] = []
    hint = ""
    try:
        xml_str = vt.get_view_xml()
        ui_tree = _summarize_ui_tree(xml_str)
        similar = similar_labels(failed_label, xml_str)
        if "ambiguous" in (error or "").lower():
            hint = _ambiguous_hint(failed_label, xml_str)
    except Exception:
        pass

    try:
        from .tools import handle_get_screen_description
        result = handle_get_screen_description({})
        if result and hasattr(result[0], 'text'):
            screen_description = result[0].text
    except Exception:
        pass

    return RecoveryContext(
        failed_action=failed_action,
        failed_label=failed_label,
        error=error,
        fallbacks_tried=fallbacks_tried or [],
        ui_tree=ui_tree,
        current_activity=current_activity,
        screen_description=screen_description,
        similar_labels=similar,
        hint=hint,
    )


_AMBIGUOUS_HINT = "several elements match; add index ('first', 'last' or N)"


def _ambiguous_hint(label: str, xml_str: str) -> str:
    """The resolver's index hint (with match positions) when it still sees the ambiguity."""
    from . import resolver as res
    if not label or not xml_str:
        return _AMBIGUOUS_HINT
    try:
        r = res.resolve(label, xml_str=xml_str)
    except Exception:
        return _AMBIGUOUS_HINT
    return res.ambiguity_hint(r) if r.ambiguous else _AMBIGUOUS_HINT


def similar_labels(label: str, xml_str: str, limit: int = 5) -> list[str]:
    """Up to ``limit`` on-screen text/content-desc values closest to ``label``.

    Strips a match prefix (exact:/contains:/regex:). Case-insensitive substring
    hits come first, then difflib close matches. Empty when nothing is close.
    """
    import difflib
    import xml.etree.ElementTree as ET

    query = re.sub(r"^(exact|contains|regex):", "", (label or "").strip()).strip()
    if not query or not xml_str:
        return []
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return []
    seen: dict[str, str] = {}
    for el in root.iter("node"):
        for attr in ("text", "content-desc"):
            v = (el.get(attr) or "").strip()
            if v and len(v) <= 80 and v.lower() not in seen:
                seen[v.lower()] = v
    q = query.lower()
    out = [v for k, v in seen.items()
           if k != q and (q in k or (len(k) >= 3 and k in q))]
    for k in difflib.get_close_matches(q, list(seen), n=limit, cutoff=0.6):
        if seen[k] not in out and k != q:
            out.append(seen[k])
    return out[:limit]


_SUMMARY_LINE_CHARS = 80  # per-label line cap in the recovery UI summary


def _summarize_ui_tree(xml_str: str) -> str:
    """Produce a concise text summary of the UI tree — top-level elements only."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return ""

    lines = []
    naf_lines = []
    labeled: list = []
    for child in root.iter():
        text = child.get("text", "")
        desc = child.get("content-desc", "")
        cls = child.get("class", "").rsplit(".", 1)[-1]
        clickable = child.get("clickable", "false") == "true"
        naf = child.get("NAF", "") == "true"
        bounds = child.get("bounds", "")

        label = text or desc
        if label:
            cx, cy = _bounds_center(bounds)
            labeled.append((label.strip(), cx, cy))
            flags = []
            if clickable:
                flags.append("clickable")
            if naf:
                flags.append("naf")
            flag_str = f" [{', '.join(flags)}]" if flags else ""
            line = f"- {label} ({cls}){flag_str}"
            if len(line) > _SUMMARY_LINE_CHARS:
                line = line[:_SUMMARY_LINE_CHARS - 1] + "…"
            lines.append(line)
        elif clickable and naf:
            # Unlabeled icon-only button — still interactive. Surface it with
            # its CENTER point anchored to the nearest labeled sibling so the
            # AI can both tap it and infer its purpose.
            naf_lines.append(
                f"- unlabeled clickable ({cls}) {_naf_anchor_center(bounds, labeled)} [naf]"
            )

        if len(lines) >= 30:
            lines.append("  ... (truncated)")
            break

    if naf_lines:
        lines.append("")
        lines.append("Unlabeled clickables (NAF):")
        lines.extend(naf_lines[:6])

    return "\n".join(lines)


def _recovery_index(p: dict) -> tuple[int | None, str]:
    """(normalized index, error): the params' optional `index`, or why it is invalid."""
    from . import resolver as res
    try:
        return res.normalize_index(p.get("index")), ""
    except res.InvalidIndex as exc:
        return None, str(exc)


def apply_recovery_action(action: RecoveryAction, strict: bool = False) -> dict:
    """Execute a recovery action sent by the AI. Returns result dict."""
    from . import device as dev

    a = action.action
    p = action.params

    index, index_error = _recovery_index(p)
    if index_error:
        return {"ok": False, "error": index_error}

    if a == "tap":
        from . import resolver as res
        label = p.get("label", "")
        r = res.resolve(label, strict=strict, index=index)
        if r.unreadable and strict:
            return {"ok": False, "error": f"screen could not be read: {r.reason}"}
        if getattr(r, "out_of_range", False):
            return {"ok": False, "error": f"'{label}' index {index} out of range ({r.matches} matches)"}
        if not r.found:
            return {"ok": False, "error": f"'{label}' not found"}
        if r.ambiguous:
            return {"ok": False, "error": f"'{label}' ambiguous ({r.matches} matches)"}
        dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=5)
        return {"ok": True, "label": label, "x": r.x, "y": r.y}

    if a == "scroll_to":
        from . import resolver as res
        from . import analysis as analysis
        label = p.get("label", "")
        direction = p.get("direction", "down")
        r = res.resolve(label, strict=strict, index=index)
        if not r.found and not getattr(r, "out_of_range", False) and not (strict and r.unreadable):
            analysis.perform_scroll(direction=direction)
            r = res.resolve(label, strict=strict, index=index)
        if strict and r.unreadable:
            return {"ok": False, "error": f"screen could not be read: {r.reason}"}
        if r.found:
            return {"ok": True, "label": label, "found": True}
        if getattr(r, "out_of_range", False):
            return {"ok": False, "error": f"'{label}' index {index} out of range ({r.matches} matches)"}
        return {"ok": False, "error": f"'{label}' not found after scroll"}

    if a == "set_text":
        from . import resolver as res
        label = p.get("label", "")
        value = p.get("value", "")
        r = res.resolve_text_field(label, strict=strict, index=index)
        if strict and r.unreadable:
            return {"ok": False, "error": f"screen could not be read: {r.reason}"}
        if getattr(r, "out_of_range", False):
            return {"ok": False, "error": f"field '{label}' index {index} out of range ({r.matches} matches)"}
        if not r.found:
            return {"ok": False, "error": f"field '{label}' not found"}
        dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=5)
        import time; time.sleep(0.3)
        dev.clear_focused_edittext(dev.get_device())
        from . import text_entry as te
        try:
            te.enter_text(dev.get_device(), value, target=r)
        except (te.UnicodeEntryUnavailable, te.TextEntryError) as e:
            return {"ok": False, "error": f"set_text '{label}': {e}"}
        return {"ok": True, "label": label, "value": value}

    if a == "press_key":
        _fallback_press_key(p.get("key", ""), RecoveryContext())
        return {"ok": True, "key": p.get("key", "")}

    if a == "tap_any":
        _fallback_tap_any(p.get("labels", []), RecoveryContext(strict=strict), index=index)
        return {"ok": True, "labels": p.get("labels", [])}

    if a == "swipe":
        x1, y1, x2, y2 = p["x1"], p["y1"], p["x2"], p["y2"]
        dur = p.get("duration_ms", 300)
        dev.get_device().shell(f"input swipe {x1} {y1} {x2} {y2} {dur}", timeout=5)
        return {"ok": True}

    if a == "wait":
        import time
        time.sleep(p.get("seconds", 1))
        return {"ok": True}

    if a == "skip":
        return {"ok": True, "skipped": True}

    return {"ok": False, "error": f"unknown recovery action '{a}'"}
