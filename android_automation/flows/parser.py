from __future__ import annotations

from pathlib import Path

import re

from .inputs import parse_input_specs
from .models import FlowDef, is_suite
from ..resolver import InvalidIndex, normalize_index

# Keys that make a screen condition (the same syntax as wait_until / assert).
CONDITION_KEYS = frozenset({"element", "not_element", "screen_has", "var", "equals", "gone"})
_OUTPUT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Every step is a dict with exactly one action key, plus optional common keys.
ACTION_KEYS = frozenset({
    # interaction
    "tap", "tap_any", "set_text", "scroll_to", "press_key", "launch",
    "long_press", "swipe", "pinch", "scroll", "scroll_to_end", "open_link",
    # control flow
    "repeat", "if", "retry", "use",
    # verify / observe
    "assert", "assert_log", "wait_until", "wait", "capture", "screenshot", "log",
})

# Steps that also take a bare string: `open_link: <uri>`, `assert_log: <regex>`.
_SCALAR_STEPS = {"open_link": "uri", "assert_log": "pattern"}

_DIRECTIONS = ("up", "down", "left", "right")

COMMON_KEYS = frozenset({"name", "optional", "fallbacks",
                         "self_heal", "goal", "hint"})

# Actions whose value must be a list of sub-steps.
BLOCK_ACTIONS = frozenset({"repeat", "if", "retry"})

# Control-flow config keys that must hold a step list.
BLOCK_FIELDS = {
    "repeat": ("do",),
    "if": ("then", "else"),
    "retry": ("do",),
}


def validate_flow(flow: FlowDef, source: str = "") -> list[str]:
    """Return a list of human-readable errors (empty = valid)."""
    errors: list[str] = []
    src = f" in {source}" if source else ""

    if not flow.name:
        errors.append(f"flow missing 'name'{src}")

    if flow.inputs is not None and not isinstance(flow.inputs, dict):
        errors.append(f"flow 'inputs' must be a mapping{src}")
    elif flow.inputs:
        errors += [f"{e}{src}" for e in parse_input_specs(flow.inputs)[1]]
    if flow.vars is not None and not isinstance(flow.vars, dict):
        errors.append(f"flow 'vars' must be a mapping{src}")
    errors += _validate_screen_key(flow.starts_on, "starts_on", src, allow_timeout=False)
    errors += _validate_screen_key(flow.ends_on, "ends_on", src, allow_timeout=True)
    if not isinstance(flow.outputs, list) or not all(
            isinstance(x, str) and _OUTPUT_NAME_RE.match(x) for x in flow.outputs):
        errors.append(f"flow 'outputs' must be a list of variable names{src}")
    if flow.max_steps is not None and (
            isinstance(flow.max_steps, bool) or not isinstance(flow.max_steps, int)
            or flow.max_steps < 1):
        errors.append(f"flow 'max_steps' must be a positive integer{src}")
    if not isinstance(flow.covers, list) or not all(
            isinstance(x, str) and x.strip() for x in flow.covers):
        errors.append(f"flow 'covers' must be a list of path globs{src}")
    if not isinstance(flow.continue_on_failure, bool):
        errors.append(f"flow 'continue_on_failure' must be true or false{src}")
    elif flow.continue_on_failure and not is_suite(flow.steps):
        errors.append(f"flow 'continue_on_failure' applies to suites only "
                      f"(every top-level step a use){src}")
    if not isinstance(flow.steps, list):
        errors.append(f"flow 'steps' must be a list{src}")
    if not isinstance(flow.on_error, list):
        errors.append(f"flow 'on_error' must be a list{src}")

    for i, step in enumerate(flow.steps):
        errors += _validate_step(step, f"step[{i}]{src}")

    for i, step in enumerate(flow.on_error):
        errors += _validate_step(step, f"on_error[{i}]{src}")

    return errors


def _validate_screen_key(cond, key: str, src: str, allow_timeout: bool) -> list[str]:
    """starts_on / ends_on: one screen condition, optionally with timeout_s (ends_on)."""
    if cond is None:
        return []
    if not isinstance(cond, dict):
        return [f"flow '{key}' must be a condition mapping, e.g. {{element: \"Home\"}}{src}"]
    kinds = [k for k in cond if k in CONDITION_KEYS]
    extra = [k for k in cond if k not in CONDITION_KEYS and k != "timeout_s"]
    errors = []
    if len(kinds) != 1:
        errors.append(f"flow '{key}' needs exactly one of {sorted(CONDITION_KEYS)}{src}")
    if extra:
        errors.append(f"flow '{key}' has unknown keys {sorted(extra)}{src}")
    if "timeout_s" in cond:
        if not allow_timeout:
            errors.append(f"flow '{key}' takes no timeout_s (it is checked once, without waiting){src}")
        elif isinstance(cond["timeout_s"], bool) or not isinstance(cond["timeout_s"], (int, float)) \
                or cond["timeout_s"] <= 0:
            errors.append(f"flow '{key}' timeout_s must be a positive number{src}")
    return errors


# Actions that take an `index` to choose one of several label matches.
_INDEX_ACTIONS = frozenset({"tap", "long_press", "set_text", "scroll_to", "tap_any"})


def _check_index(value, where: str) -> list[str]:
    """An `index` must be 'first', 'last' or a non-zero whole number.

    Templated values (`${var}`, `{{...}}`) are checked when the step runs.
    """
    if isinstance(value, str) and ("{{" in value or "${" in value):
        return []
    try:
        normalize_index(value)
    except InvalidIndex as exc:
        return [f"{where}: {exc}"]
    return []


def _validate_step(step, where: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(step, dict):
        errors.append(f"{where}: must be a mapping")
        return errors

    action_keys = [k for k in step.keys() if k in ACTION_KEYS]
    if len(action_keys) != 1:
        errors.append(
            f"{where}: must have exactly one action key "
            f"(got {action_keys or list(step.keys())})"
        )
        return errors

    action = action_keys[0]
    cfg = step[action]
    extra = set(step.keys()) - ACTION_KEYS - COMMON_KEYS
    if extra:
        errors.append(f"{where}: unknown keys {sorted(extra)}")

    if action in _SCALAR_STEPS and isinstance(cfg, str):
        # Normalised in place, so the engine only ever sees the mapping form.
        cfg = step[action] = {_SCALAR_STEPS[action]: cfg}

    if not isinstance(cfg, dict):
        errors.append(f"{where} ({action}): config must be a mapping")
        return errors

    for key in sorted(set(cfg) & COMMON_KEYS):
        sid = f"{where} '{step['name']}'" if step.get("name") else where
        errors.append(
            f"{sid} ({action}): '{key}' is a step-level key and has no effect inside "
            f"'{action}'; place it beside '{action}:' at the step level "
            f"(`- {action}: {{...}}` then `{key}: ...` indented the same as `{action}:`)")

    if action in _INDEX_ACTIONS and "index" in cfg:
        errors += _check_index(cfg["index"], where)
        if action in ("tap", "long_press") and "label" not in cfg:
            errors.append(f"{where}: index needs a label")
    if action == "capture" and isinstance(cfg.get("from"), dict) and "index" in cfg["from"]:
        errors += _check_index(cfg["from"]["index"], where)

    if action == "tap":
        if "label" not in cfg and not ("x" in cfg and "y" in cfg):
            errors.append(f"{where}: tap needs 'label' (or 'x' and 'y')")
    elif action == "long_press":
        if "label" not in cfg and not ("x" in cfg and "y" in cfg):
            errors.append(f"{where}: long_press needs 'label' (or 'x' and 'y')")
    elif action == "swipe":
        has_pts = all(k in cfg for k in ("x1", "y1", "x2", "y2"))
        if not has_pts and cfg.get("direction") not in _DIRECTIONS:
            errors.append(f"{where}: swipe needs 'x1','y1','x2','y2' or "
                          f"'direction' (up/down/left/right)")
    elif action == "pinch":
        if "direction" in cfg and cfg["direction"] not in ("in", "out"):
            errors.append(f"{where}: pinch 'direction' must be 'in' (zoom out) or 'out' (zoom in)")
    elif action in ("scroll", "scroll_to_end"):
        if "direction" in cfg and cfg["direction"] not in _DIRECTIONS:
            errors.append(f"{where}: {action} 'direction' must be up/down/left/right")
    elif action == "tap_any":
        if not isinstance(cfg.get("labels"), list) or not cfg.get("labels"):
            errors.append(f"{where}: tap_any needs non-empty 'labels' list")
    elif action == "set_text":
        if "label" not in cfg or "value" not in cfg:
            errors.append(f"{where}: set_text needs 'label' and 'value'")
    elif action == "scroll_to":
        if "label" not in cfg:
            errors.append(f"{where}: scroll_to needs 'label'")
    elif action == "press_key":
        if "key" not in cfg:
            errors.append(f"{where}: press_key needs 'key'")
    elif action == "open_link":
        if not isinstance(cfg.get("uri"), str) or not cfg.get("uri"):
            errors.append(f"{where}: open_link needs 'uri'")
    elif action == "assert_log":
        pattern = cfg.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            errors.append(f"{where}: assert_log needs 'pattern' (a regex)")
        elif "${" not in pattern:
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"{where}: assert_log 'pattern' is not a valid regex: {exc}")
    elif action == "launch":
        if not isinstance(cfg.get("package"), str) or not cfg.get("package"):
            errors.append(f"{where}: launch needs 'package'")
        for flag in ("stop_first", "clear_data"):
            if flag in cfg and not isinstance(cfg[flag], bool):
                errors.append(f"{where}: launch '{flag}' must be true or false")
    elif action in BLOCK_ACTIONS:
        for field in BLOCK_FIELDS[action]:
            if field in cfg:
                if not isinstance(cfg[field], list):
                    errors.append(f"{where} ({action}): '{field}' must be a list")
                else:
                    for j, sub in enumerate(cfg[field]):
                        errors += _validate_step(sub, f"{where}.{field}[{j}]")
        if action == "repeat":
            if "times" not in cfg and "while" not in cfg and "until" not in cfg:
                errors.append(f"{where}: repeat needs 'times', 'while', or 'until'")
            if "do" not in cfg:
                errors.append(f"{where}: repeat needs 'do'")
        if action == "if":
            if "condition" not in cfg and not any(
                    k in cfg for k in ("element", "not_element", "screen_has", "var", "equals")):
                errors.append(f"{where}: if needs 'condition' (or an inline condition)")
            if "then" not in cfg:
                errors.append(f"{where}: if needs 'then'")
        if action == "retry":
            if "do" not in cfg:
                errors.append(f"{where}: retry needs 'do'")
    elif action == "use":
        if "flow" not in cfg:
            errors.append(f"{where}: use needs 'flow'")
    elif action == "assert":
        valid = {"element", "not_element", "screen_has", "var", "equals"}
        if not any(k in cfg for k in valid):
            errors.append(f"{where}: assert needs one of {sorted(valid)}")
    elif action == "wait_until":
        valid = {"element", "not_element", "screen_has", "var", "equals", "gone"}
        if not any(k in cfg for k in valid):
            errors.append(f"{where}: wait_until needs one of {sorted(valid)}")
    elif action == "wait":
        if "seconds" not in cfg:
            errors.append(f"{where}: wait needs 'seconds'")
    elif action == "capture":
        if "var" not in cfg or "from" not in cfg:
            errors.append(f"{where}: capture needs 'var' and 'from' (from has 'label')")
    elif action == "screenshot":
        if "to" not in cfg:
            errors.append(f"{where}: screenshot needs 'to'")
    elif action == "log":
        if "message" not in cfg:
            errors.append(f"{where}: log needs 'message'")

    # Validate fallbacks if present
    fallbacks = step.get("fallbacks")
    if fallbacks is not None:
        if not isinstance(fallbacks, list):
            errors.append(f"{where}: 'fallbacks' must be a list")
        else:
            valid_fb_types = {"scroll_to", "tap_any", "press_key", "wait"}
            for j, fb in enumerate(fallbacks):
                if not isinstance(fb, dict):
                    errors.append(f"{where}.fallbacks[{j}]: must be a mapping")
                    continue
                fb_type = fb.get("type", "")
                if fb_type not in valid_fb_types:
                    errors.append(f"{where}.fallbacks[{j}]: unknown type '{fb_type}' (valid: {sorted(valid_fb_types)})")
                if fb_type == "scroll_to" and "label" not in fb:
                    errors.append(f"{where}.fallbacks[{j}]: scroll_to needs 'label'")
                if fb_type == "tap_any" and not isinstance(fb.get("labels"), list):
                    errors.append(f"{where}.fallbacks[{j}]: tap_any needs 'labels' list")
                if fb_type == "press_key" and "key" not in fb:
                    errors.append(f"{where}.fallbacks[{j}]: press_key needs 'key'")
                if fb_type == "wait" and "seconds" not in fb:
                    errors.append(f"{where}.fallbacks[{j}]: wait needs 'seconds'")
                if fb_type in ("scroll_to", "tap_any") and "index" in fb:
                    errors += _check_index(fb["index"], f"{where}.fallbacks[{j}]")

    return errors


def parse_flow(raw: str, source: str = "") -> FlowDef:
    """Parse YAML text into a FlowDef; raises ValueError on structural problems."""
    import yaml

    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML parse error{(' in ' + source) if source else ''}: {exc}")

    if not isinstance(data, dict):
        raise ValueError("flow must be a YAML mapping")

    flow = FlowDef(
        name=str(data.get("name", "")),
        description=str(data.get("description", "")),
        inputs=dict(data.get("inputs") or {}),
        vars=dict(data.get("vars") or {}),
        steps=data.get("steps") or [],
        on_error=data.get("on_error") or [],
        source_path=source,
        starts_on=data.get("starts_on"),
        ends_on=data.get("ends_on"),
        outputs=data.get("outputs") or [],
        max_steps=data.get("max_steps"),
        continue_on_failure=data.get("continue_on_failure", False),
        covers=data.get("covers") or [],
    )

    errors = validate_flow(flow, source)
    if errors:
        raise ValueError("Invalid flow:\n  " + "\n  ".join(errors))

    return flow


def parse_flow_file(path: str | Path) -> FlowDef:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Flow file not found: {p}")
    return parse_flow(p.read_text(encoding="utf-8"), source=str(p))
