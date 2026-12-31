"""Inline (`act`) steps — the flow engine without a file.

`run_flow` needs a YAML file on disk, which is right for committed suites and
useless for the ad-hoc sequence that dominates a QA session ("add 3 items, set
the quantity, assert the total"). This module turns an inline list into a
`FlowDef` and hands it to the same executor — no second engine.

Accepted step shapes (flow vocabulary, plus the shorthands that make an inline
list readable):

    {"tap": {"label": "Coca cola"}}      {"tap_text": "Coca cola"}
    {"set_text": {"label": "Qty", "value": "2"}}
    {"wait": 0.6}                        {"wait": {"seconds": 0.6}}
    {"assert": "Total: $5.900"}          {"assert": {"screen_has": "Total"}}
    {"press_key": "BACK"}                {"scroll_to": {"label": "Total"}}

No `wait` is needed after a tap by label (it already settles 0.8 s), so chain
label steps directly. Use `wait_until` only for slow content (network, loading):
each poll costs a UI dump. Coordinate taps do not settle.

`act` is interactive, so its steps fail fast (see `fail_fast`): a missing label
reports at once instead of scrolling for it. `assert` keeps its one retry.
"""

from __future__ import annotations

from .models import FlowDef
from .parser import BLOCK_FIELDS, validate_flow

# Shorthand name -> canonical flow action.
_ALIASES = {
    "tap_text": "tap",
    "tap_label": "tap",
    "type": "set_text",
    "enter_text": "set_text",
    "key": "press_key",
    "delay": "wait",
    "sleep": "wait",
    "assert_text": "assert",
    "expect": "assert",
    "scroll_until": "scroll_to",
}

# Actions whose config is a bare scalar in the shorthand form.
_SCALAR_ACTIONS = {"tap": "label", "set_text": "label", "press_key": "key",
                   "wait": "seconds", "log": "message",
                   "long_press": "label", "swipe": "direction",
                   "scroll": "direction", "scroll_to_end": "direction",
                   "open_link": "uri", "assert_log": "pattern"}


def _normalize_step(step: dict) -> dict:
    """Rewrite one shorthand step into canonical flow form (no-op if canonical)."""
    if not isinstance(step, dict):
        return step

    out: dict = {}
    for key, value in step.items():
        action = _ALIASES.get(key, key)

        # `{"wait": 0.6}` / `{"assert": "text"}` / `{"press_key": "BACK"}`
        if action in _SCALAR_ACTIONS and not isinstance(value, dict):
            field = _SCALAR_ACTIONS[action]
            # `{"tap": "X"}` -> {"tap": {"label": "X"}}
            value = {field: value}
        elif action == "assert" and isinstance(value, str):
            value = {"screen_has": value}
        elif action == "wait" and isinstance(value, (int, float)):
            value = {"seconds": value}

        # Unknown-but-dict values pass through untouched so validate_flow can
        # report them instead of us silently dropping a step.
        out[action] = value
    return out


def fail_fast(steps: list) -> list:
    """Copies of validated steps with `self_heal: false` wherever it is unset,
    nested blocks included. `assert` is left alone: its derived fallback is a
    cheap 0.5 s retry that avoids a false failure after a transition. Saved
    flows reached through `use` are not touched.
    """
    out = []
    for step in steps:
        step = dict(step)
        if "assert" not in step:
            step.setdefault("self_heal", False)
        for action, fields in BLOCK_FIELDS.items():
            cfg = step.get(action)
            if isinstance(cfg, dict):
                step[action] = {k: fail_fast(v) if k in fields else v
                                for k, v in cfg.items()}
        out.append(step)
    return out


def steps_to_flow(steps: list, name: str = "inline") -> tuple[FlowDef, list[str]]:
    """Build a FlowDef from inline steps. Returns (flow, errors)."""
    if not isinstance(steps, list) or not steps:
        return FlowDef(name=name), ["steps must be a non-empty list"]

    normalized: list[dict] = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            return FlowDef(name=name), [f"step {i}: must be a mapping, got {type(step).__name__}"]
        normalized.append(_normalize_step(step))

    flow = FlowDef(name=name, steps=normalized)
    errors = validate_flow(flow, source="<inline>")
    return flow, errors
