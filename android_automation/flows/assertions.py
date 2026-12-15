from __future__ import annotations

import re

from .. import resolver as res
from .errors import ScreenUnreadable
from ..device_errors import DeviceUnreachable


def _apply_match(spec: str, value: str) -> bool:
    """Apply a match spec (regex:/exact:/contains:/bare) to a value."""
    if spec.startswith("regex:"):
        return bool(re.search(spec[len("regex:"):], value))
    if spec.startswith("exact:"):
        return value == spec[len("exact:"):]
    if spec.startswith("contains:"):
        return spec[len("contains:"):] in value
    return value == spec


def _tree(ctx, reuse: bool, err_prefix: str = "") -> str:
    """The UI tree for one condition evaluation.

    ``reuse`` takes the tree the previous condition dumped (``ctx.last_tree``)
    without a device call. Otherwise the tree is dumped now and recorded on the
    context, so a later ``starts_on`` can reuse it. A failed dump raises
    ScreenUnreadable (never "absent"); device loss propagates.
    """
    if reuse and ctx is not None and getattr(ctx, "last_tree", None) is not None:
        return ctx.last_tree
    try:
        xml = res.get_view_xml()  # the same dump the resolver takes for a missing tree
    except DeviceUnreachable:
        raise
    except Exception as exc:
        raise ScreenUnreadable(f"{err_prefix}{exc}") from exc
    if ctx is not None:
        ctx.last_tree = xml
    return xml


def evaluate_condition(cond: dict, ctx, reuse_tree: bool = False) -> tuple[bool, str]:
    """Evaluate a single condition dict → (passed, detail).

    Supported condition keys (exactly one):
      - element: "<label>"        element with label is visible
      - not_element: "<label>"    element with label is NOT visible
        (labels: bare = exact full text/content-desc, case-sensitive;
         "contains:<t>" / "regex:<p>" / "exact:<t>" are explicit)
      An unreadable UI tree raises ScreenUnreadable for every kind (never "absent").
      - screen_has: "<text>"      some element text contains <text>
      - var: {name, equals} | {name, matches: <spec>}
      - equals: {value, match: <spec>}

    ``reuse_tree=True`` evaluates against ``ctx.last_tree`` when the context has
    one (starts_on uses this). Otherwise the screen is dumped and recorded on
    ``ctx.last_tree``.

    The caller renders ``${var}`` templating first (the engine does, right
    before each evaluation); ``ctx`` only supplies variables for ``var``.
    """
    if not isinstance(cond, dict):
        return False, "condition must be a dict"

    keys = [k for k in cond.keys() if k in
            ("element", "not_element", "screen_has", "var", "equals")]
    if len(keys) != 1:
        return False, f"condition needs exactly one key, got {list(cond.keys())}"

    key = keys[0]

    if key == "element":
        r = res.resolve(str(cond["element"]), strict=True, xml_str=_tree(ctx, reuse_tree, "tree_error: "))
        if r.unreadable:
            raise ScreenUnreadable(r.reason)
        return r.found, f"element '{cond['element']}': {'found' if r.found else 'not found'}"

    if key == "not_element":
        r = res.resolve(str(cond["not_element"]), strict=True, xml_str=_tree(ctx, reuse_tree, "tree_error: "))
        if r.unreadable:
            raise ScreenUnreadable(r.reason)
        return (not r.found), f"element '{cond['not_element']}': {'found (expected absent)' if r.found else 'absent'}"

    if key == "screen_has":
        needle = str(cond["screen_has"]).lower()
        from .. import view_tree as vt
        raw = _tree(ctx, reuse_tree)
        try:
            xml = vt.collapse_view_xml(raw)
        except DeviceUnreachable:
            raise
        except Exception as exc:
            raise ScreenUnreadable(str(exc)) from exc
        texts = re.findall(r'text="([^"]*)"', xml)
        texts += re.findall(r'content-desc="([^"]*)"', xml)
        hit = any(needle in t.lower() for t in texts if t)
        return hit, f"screen_has '{needle}': {'found' if hit else 'not found'}"

    if key == "var":
        vcfg = cond["var"]
        name = vcfg.get("name", "")
        value = ctx.get(name)
        if "equals" in vcfg:
            want = str(vcfg["equals"])
            ok = value == want
            return ok, f"var '{name}' == '{want}': {value!r}"
        if "matches" in vcfg:
            spec = str(vcfg["matches"])
            ok = _apply_match(spec, value)
            return ok, f"var '{name}' matches '{spec}': {value!r}"
        return False, f"var condition needs 'equals' or 'matches'"

    if key == "equals":
        value = str(cond["equals"].get("value", ""))
        spec = str(cond["equals"].get("match", ""))
        ok = _apply_match(spec, value)
        return ok, f"value '{value}' vs spec '{spec}': {'match' if ok else 'no match'}"

    return False, "unreachable"
