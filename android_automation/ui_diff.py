"""Structural UI diff — a "git diff" for the Android view tree.

Given a snapshot taken just before an action and one taken just after,
compute what actually changed: nodes added, nodes removed, and nodes whose
state or text flipped. Renders compactly so the AI can see the effect of a
tap without reading two near-identical full trees.

Nodes are matched by an identity key of (type, resource_id, content_desc,
hint) — the attributes that define WHAT a node is. Text and state flags are
the MUTABLE parts compared within a matched identity, so a text change or a
checked-flip reads as "modified" instead of remove+add.
"""

from __future__ import annotations

import os
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter

from . import device as dev
from . import view_tree as vt
from . import window as win
from .models import UiNode

_STATE_FLAGS = ("checked", "enabled", "focused", "selected", "naf")
_MAX_LIST = 10
# Top/bottom share of the screen where system bars, app bars and nav bars live.
_EDGE = 0.14
# Under this surviving share of the previous content, it is a new screen.
_NEW_SCREEN_BELOW = 0.4
# Named elements listed for a dialog that fills a new screen.
_MAX_DIALOG_LIST = 30


def _flatten(node: UiNode) -> list[UiNode]:
    out = [node]
    for c in node.children:
        out.extend(_flatten(c))
    return out


def _base_key(n: UiNode):
    return (n.type, n.resource_id, n.content_desc, n.hint)


def _label(n: UiNode) -> str:
    parts = [n.type]
    if n.resource_id:
        parts.append(f"#{n.resource_id}")
    if n.text:
        parts.append(f'"{n.text}"')
    elif n.content_desc:
        parts.append(f'(desc="{n.content_desc}")')
    if n.hint:
        parts.append(f'hint="{n.hint}"')
    return " ".join(parts)


def _bounds_y(n: UiNode) -> int:
    m = re.match(r"\[\d+,(\d+)\]\[\d+,\d+\]", n.bounds or "")
    return int(m.group(1)) if m else 0


# ── Snapshot cache ─────────────────────────────────────────────────────────
# A diff needs a before- and an after-snapshot, and one `uiautomator dump` costs
# ~2.25 s on the test device. The before-state is almost always the tree the
# previous action already produced, so keep the last snapshot and reuse it when
# it is fresh. Any interaction invalidates it; `diff_fresh=true` bypasses it.
#
# TTL guards against the app changing on its own (animation, auto-navigation,
# push) with no tool call in between — the one case the cache cannot see.
SNAPSHOT_TTL_S = float(os.environ.get("DIFF_SNAPSHOT_TTL", "8"))

_cache: dict = {"snap": None, "at": 0.0}


def build_snapshot(tree_xml: str, window_info: dict | None = None,
                   activity: str | None = None) -> dict:
    """Snapshot from an already-dumped tree. Pass window_info/activity when the
    caller already has them, to avoid a second dumpsys."""
    root = ET.fromstring(tree_xml)
    tree = vt.build_ui_tree(root)
    wi = window_info if window_info is not None else win.get_window_info()
    dialog = wi.get("hasDialog", False) or any(w.get("isDialog") for w in wi.get("windows", []))
    nodes = [n for n in _flatten(tree) if not n.virtual]
    return {"tree": tree, "nodes": nodes, "window_info": wi, "xml": tree_xml,
            "activity": activity if activity is not None else dev.cached_activity(),
            "has_dialog": dialog}


def snapshot() -> dict:
    """Capture the collapsed tree, window info, and activity (one dump)."""
    return snapshot_from_raw(vt.get_view_xml())


def snapshot_from_raw(raw_xml: str) -> dict:
    """Snapshot from a raw (uncollapsed) dump — no extra UI dump. The raw tree
    stays in ``raw_xml`` for callers that compare raw trees."""
    snap = build_snapshot(vt.collapse_view_xml(raw_xml))
    snap["raw_xml"] = raw_xml
    remember(snap)
    return snap


def snapshot_from_xml(xml_str: str) -> dict:
    """Snapshot from a tree that was already dumped — no extra device call."""
    snap = build_snapshot(xml_str)
    remember(snap)
    return snap


def remember(snap: dict) -> None:
    _cache["snap"] = snap
    _cache["at"] = time.monotonic()


def cached(max_age: float | None = None) -> dict | None:
    """The last snapshot if it is still fresh, else None."""
    snap = _cache["snap"]
    if snap is None:
        return None
    ttl = SNAPSHOT_TTL_S if max_age is None else max_age
    if ttl <= 0 or (time.monotonic() - _cache["at"]) > ttl:
        return None
    return snap


def invalidate() -> None:
    _cache["snap"] = None
    _cache["at"] = 0.0


def _compare(bn: UiNode, an: UiNode) -> dict | None:
    diffs = {}
    if bn.text != an.text:
        diffs["text"] = (bn.text, an.text)
    for f in _STATE_FLAGS:
        bv, av = getattr(bn, f), getattr(an, f)
        if bv != av:
            diffs[f] = (bv, av)
    if not diffs:
        return None
    return {"label": _label(an), "bounds": an.bounds, "diffs": diffs}


def diff(before: dict, after: dict) -> dict:
    """Compute structural differences between two snapshots."""
    b_nodes, a_nodes = before["nodes"], after["nodes"]
    b_by_key: dict = {}
    a_by_key: dict = {}
    for n in b_nodes:
        b_by_key.setdefault(_base_key(n), []).append(n)
    for n in a_nodes:
        a_by_key.setdefault(_base_key(n), []).append(n)

    added, removed, modified = [], [], []
    for k in set(b_by_key) | set(a_by_key):
        b_list = b_by_key.get(k, [])
        a_list = a_by_key.get(k, [])
        common = min(len(b_list), len(a_list))
        removed.extend(b_list[common:])
        added.extend(a_list[common:])
        for bn, an in zip(b_list[:common], a_list[:common]):
            m = _compare(bn, an)
            if m:
                modified.append(m)

    added.sort(key=_bounds_y)
    removed.sort(key=_bounds_y)

    changes: dict = {
        "added": added, "removed": removed, "modified": modified,
        "elements_before": len(b_nodes), "elements_after": len(a_nodes),
    }
    if before["has_dialog"] != after["has_dialog"]:
        changes["dialog"] = "opened" if after["has_dialog"] else "closed"
    if before["activity"] != after["activity"]:
        changes["activity"] = (before["activity"], after["activity"])
    return changes


def _rect(n: UiNode) -> tuple:
    m = re.match(r"\[-?\d+,(-?\d+)\]\[-?\d+,(-?\d+)\]", n.bounds or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _content(n: UiNode):
    return _base_key(n) + (n.text,)


def screen_change(before: dict, after: dict) -> str:
    """"new screen" or "update", by how much of the previous content survived.

    Only nodes that show or name something count (bare containers always
    "survive"). Unchanged nodes in the top and bottom edges are persistent
    chrome (system bars, app bar, bottom navigation) and are left out, so a
    navigation inside one Activity is not hidden by them.
    """
    if before["activity"] != after["activity"]:
        return "new screen"

    def named(snap):
        return [n for n in snap["nodes"]
                if n.text or n.content_desc or n.hint or n.resource_id]

    old, new = named(before), named(after)
    height = max((_rect(n)[1] for n in before["nodes"]), default=0)

    def at_edge(n):
        top, bottom = _rect(n)
        return bottom <= height * _EDGE or top >= height * (1 - _EDGE)

    chrome = (Counter((_content(n), n.bounds) for n in old if at_edge(n))
              & Counter((_content(n), n.bounds) for n in new if at_edge(n)))
    body = Counter(_content(n) for n in old)
    body.subtract(key for key, _ in chrome.elements())
    rest = Counter(_content(n) for n in new)
    rest.subtract(key for key, _ in chrome.elements())
    total = sum((+body).values())
    survived = sum((+body & +rest).values())
    # One changed value is never a new screen, however little else there is.
    if total - survived >= 2 and survived < total * _NEW_SCREEN_BELOW:
        return "new screen"
    return "update"


def _fmt_diffs(diffs: dict) -> str:
    parts = []
    if "text" in diffs:
        parts.append(f'text "{diffs["text"][0]}" → "{diffs["text"][1]}"')
    for f in _STATE_FLAGS:
        if f in diffs:
            parts.append(f"{f}: {str(diffs[f][0]).lower()} → {str(diffs[f][1]).lower()}")
    return "; ".join(parts)


def _app_dialogs(snap: dict) -> list:
    """Visible dialog windows of the snapshot, system overlays left out."""
    return [w for w in snap["window_info"].get("windows", [])
            if w.get("isDialog") and w.get("visible")
            and w.get("package", "") not in ("com.android.systemui", "com.google.android.tts")]


def _screen_summary(snap: dict, max_lines: int = 6) -> str:
    """Compact after-state summary from describe_screen (title, tabs, key lines)."""
    try:
        from .analysis import describe_screen
        full = describe_screen(snap.get("xml", ""), [])
        lines = [l for l in full.splitlines() if l.strip()]
        return "\n".join(lines[:max_lines])
    except Exception:
        return snap.get("activity", "")


def _full_summary(snap: dict) -> str:
    """The whole describe_screen output, or "" when the tree cannot be described."""
    try:
        from .analysis import describe_screen
        full = describe_screen(snap.get("xml", ""), _app_dialogs(snap))
    except Exception:
        return ""
    return "" if full.startswith("_(") else full


def _dialog_contents(snap: dict) -> list[str]:
    """Every named element of a dialog: the summary caps its labels and actions."""
    named = sorted((n for n in snap["nodes"] if n.text or n.content_desc or n.hint),
                   key=_bounds_y)
    lines = [f"**dialog contents ({len(named)})**"]
    lines += [f"  {_label(n)} @{n.bounds}" for n in named[:_MAX_DIALOG_LIST]]
    if len(named) > _MAX_DIALOG_LIST:
        lines.append(f"  … and {len(named) - _MAX_DIALOG_LIST} more")
    return lines


def render(before: dict, after: dict) -> str:
    """Compact git-diff-style rendering of two snapshots.

    On a new screen the added/removed/modified lists mostly repeat the screen
    itself, so the full screen summary replaces them. Updates keep the lists.
    """
    c = diff(before, after)
    changed = c["added"] or c["removed"] or c["modified"] or "activity" in c
    kind = screen_change(before, after) if changed else ""
    full = _full_summary(after) if kind == "new screen" else ""
    lines = ["## UI diff", ""]
    lines.append("after:")
    lines.append(full or _screen_summary(after))
    lines.append("")

    if changed and "dialog" not in c:   # the dialog line already says what happened
        lines.append(f"- **screen**: {kind}")
    if "dialog" in c:
        lines.append(f"- **dialog {c['dialog']}**")
    if "activity" in c:
        lines.append(f"- **activity**: {c['activity'][0]} → {c['activity'][1]}")

    if full:
        if c.get("dialog") == "opened" or _app_dialogs(after):
            lines.extend(_dialog_contents(after))
        c = dict(c, added=[], removed=[], modified=[])
    if c["added"]:
        lines.append(f"**+ added ({len(c['added'])})**")
        for n in c["added"][:_MAX_LIST]:
            lines.append(f"  + {_label(n)} @{n.bounds}")
        if len(c["added"]) > _MAX_LIST:
            lines.append(f"  + … and {len(c['added']) - _MAX_LIST} more")
    if c["removed"]:
        lines.append(f"**- removed ({len(c['removed'])})**")
        for n in c["removed"][:_MAX_LIST]:
            lines.append(f"  - {_label(n)} @{n.bounds}")
        if len(c["removed"]) > _MAX_LIST:
            lines.append(f"  - … and {len(c['removed']) - _MAX_LIST} more")
    if c["modified"]:
        lines.append(f"**~ modified ({len(c['modified'])})**")
        for m in c["modified"][:_MAX_LIST]:
            lines.append(f"  ~ {m['label']}: {_fmt_diffs(m['diffs'])}")
        if len(c["modified"]) > _MAX_LIST:
            lines.append(f"  ~ … and {len(c['modified']) - _MAX_LIST} more")

    if not (changed or "dialog" in c):
        lines.append("- no visible changes")
    lines.append("")
    lines.append(f"elements: {c['elements_before']} → {c['elements_after']} "
                 f"({'+' if c['elements_after'] >= c['elements_before'] else ''}"
                 f"{c['elements_after'] - c['elements_before']})")
    return "\n".join(lines)
