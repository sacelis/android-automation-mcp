from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Optional

from . import config
from .view_tree import find_clickable_ancestor, collect_child_text, parse_bounds_rect


def element_to_info(el: ET.Element, root: ET.Element | None = None) -> dict:
    bounds = el.get("bounds", "")
    cx, cy = (0, 0)
    from .view_tree import parse_bounds
    if bounds:
        try:
            cx, cy = parse_bounds(bounds)
        except ValueError:
            pass
    info = {
        "bounds": bounds,
        "x": cx,
        "y": cy,
        "class": el.get("class", ""),
        "text": el.get("text", ""),
        "resource_id": el.get("resource-id", ""),
        "content_desc": el.get("content-desc", ""),
        "clickable": el.get("clickable", "") == "true",
        "enabled": el.get("enabled", "") == "true",
        "scrollable": el.get("scrollable", "") == "true",
        "checkable": el.get("checkable", "") == "true",
        "checked": el.get("checked", "") == "true",
        "focusable": el.get("focusable", "") == "true",
        "focused": el.get("focused", "") == "true",
        "long_clickable": el.get("long-clickable", "") == "true",
        "selected": el.get("selected", "") == "true",
        "naf": el.get("NAF", "") == "true",
        "index": el.get("index", ""),
        "package": el.get("package", ""),
    }
    if root is not None:
        info["role"] = infer_role(el, root)
    return info


_COMPACT_FLAGS = ("checked", "selected", "focused", "scrollable", "long_clickable")


def compact_match(info: dict) -> str:
    """One-line rendering of a match, same shape as a `get_ui_tree` node.

    ``Text "Coca cola" [240,799][840,836] clickable``
    ``Button #pay_now "Pay it now" [700,1900][1000,2050] clickable``

    The full 20-key record (``element_to_info``) is ~500 B per match; this is
    ~50 B and carries the three things a caller actually needs to act: what it
    is, what it says, and where it is.
    """
    cls = (info.get("class") or "").split(".")[-1] or "View"
    parts = [cls]
    rid = info.get("resource_id") or ""
    if rid:
        parts.append("#" + rid.split("/")[-1])
    text = info.get("text") or ""
    desc = info.get("content_desc") or ""
    if text:
        parts.append(f'"{text}"')
    elif desc:
        parts.append(f'(desc="{desc}")')
    parts.append(info.get("bounds") or "")
    if info.get("clickable"):
        parts.append("clickable")
    for flag in _COMPACT_FLAGS:
        if info.get(flag):
            parts.append(flag)
    if info.get("enabled") is False:
        parts.append("disabled")
    return " ".join(p for p in parts if p)


def search_elements(
    xml_str: str,
    text: str | None = None,
    resource_id: str | None = None,
    content_desc: str | None = None,
    class_type: str | None = None,
    clickable: bool | None = None,
    enabled: bool | None = None,
) -> list[dict]:
    root = ET.fromstring(xml_str)
    results: list[dict] = []

    class_filter: str | None = None
    match_by_role = False
    semantic_types = {"card", "nav_item", "tab", "fab", "chip", "filter",
                      "menu_item", "list_item", "nav", "switch", "slider",
                      "dropdown", "progress", "scroll", "list"}
    if class_type:
        class_type_lower = class_type.lower().strip()
        for key, cls in config.ELEMENT_TYPES.items():
            if key in class_type_lower or class_type_lower in key:
                class_filter = cls
                break
        if class_filter is None:
            if class_type_lower in semantic_types:
                match_by_role = True
                class_filter = class_type_lower
            else:
                class_filter = class_type

    for el in root.iter():
        if text is not None:
            el_text = el.get("text", "")
            if text.lower() not in el_text.lower():
                continue

        if resource_id is not None:
            el_id = el.get("resource-id", "")
            if resource_id not in el_id:
                continue

        if content_desc is not None:
            el_cd = el.get("content-desc", "")
            if content_desc.lower() not in el_cd.lower():
                continue

        if class_filter is not None:
            el_class = el.get("class", "")
            matched = class_filter in el_class
            if not matched and match_by_role:
                role = infer_role(el, root)
                matched = role == class_filter
            if not matched:
                continue

        target = el
        if clickable is True:
            el_clickable = el.get("clickable", "") == "true"
            if not el_clickable:
                ancestor = find_clickable_ancestor(el, root)
                if ancestor is not None:
                    target = ancestor
                else:
                    continue

        if enabled is not None:
            target_enabled = target.get("enabled", "") == "true"
            if target_enabled != enabled:
                continue

        results.append(element_to_info(target, root))

    return results


def _is_scrollable(node: ET.Element) -> bool:
    if node.get("scrollable", "") == "true":
        return True
    cls = (node.get("class", "") or "").split(".")[-1]
    return cls.lower() in config.SCROLLABLE_CLASSES


def has_scrollable_ancestor(el: ET.Element, root: ET.Element) -> bool:
    if _is_scrollable(el):
        return True
    parent_map = {c: p for p in root.iter() for c in p}
    current = parent_map.get(el)
    while current is not None:
        if _is_scrollable(current):
            return True
        current = parent_map.get(current)
    for child in el.iter():
        if child is el:
            continue
        if _is_scrollable(child):
            return True
    return False


# ---------------------------------------------------------------------------
# Structural pattern matching — no coordinate thresholds
# ---------------------------------------------------------------------------

def _short_class(el: ET.Element) -> str:
    cls = el.get("class", "")
    return cls.split(".")[-1] if cls else "View"


def _structural_fingerprint(el: ET.Element, depth: int = 2) -> str:
    """Structural signature of a node based on its children's types and
    flags.  Ignores coordinates, text content, and bounds — only the
    shape of the tree matters so that siblings with the same layout
    structure produce the same fingerprint."""
    if depth <= 0 or len(el) == 0:
        parts = [_short_class(el)]
        if el.get("text", "").strip():
            parts.append("t")
        if el.get("content-desc", "").strip():
            parts.append("d")
        if el.get("scrollable", "") == "true":
            parts.append("r")
        return "|".join(parts)
    child_fps = sorted(_structural_fingerprint(c, depth - 1) for c in el)
    me = _structural_fingerprint(el, 0)
    return f"{me}[{','.join(child_fps)}]"


def _find_structural_siblings(el: ET.Element,
                               root: ET.Element) -> list[ET.Element] | None:
    """If *el* is one of a group of siblings that share the same structural
    fingerprint, return the full group.  Otherwise return *None*."""
    parent_map = {c: p for p in root.iter() for c in p}
    parent = parent_map.get(el)
    if parent is None:
        return None
    my_fp = _structural_fingerprint(el)
    siblings = [c for c in parent if c.tag == "node" and c is not el]
    if len(siblings) < 1:
        return None
    group = [el]
    for s in siblings:
        if _structural_fingerprint(s) == my_fp:
            group.append(s)
    return group if len(group) >= 2 else None


def _is_list_container(el: ET.Element) -> bool:
    """True if this node is a scrollable list container with repeated items."""
    if not _is_scrollable(el):
        return False
    children = [c for c in el if c.tag == "node"]
    if len(children) < 2:
        return False
    fps = set(_structural_fingerprint(c) for c in children)
    most_common = max(fps, key=lambda fp: sum(
        1 for c in children if _structural_fingerprint(c) == fp))
    count = sum(1 for c in children if _structural_fingerprint(c) == most_common)
    return count >= 2


def _has_sibling_group(parent: ET.Element) -> bool:
    """True if *parent* has at least 2 children sharing a fingerprint."""
    children = [c for c in parent if c.tag == "node"]
    if len(children) < 2:
        return False
    fps = set(_structural_fingerprint(c) for c in children)
    for fp in fps:
        count = sum(1 for c in children if _structural_fingerprint(c) == fp)
        if count >= 2:
            return True
    return False


# ---------------------------------------------------------------------------
# Role inference (no pixel thresholds, structure-based)
# ---------------------------------------------------------------------------

def infer_role(el: ET.Element, root: ET.Element,
               viewport_h: int | None = None) -> str | None:
    cls = el.get("class", "")
    short_cls = _short_class(el)
    clickable = el.get("clickable", "") == "true"
    has_label = bool(el.get("text", "").strip()
                     or el.get("content-desc", "").strip())
    child_count = len(el)
    in_scrollable = has_scrollable_ancestor(el, root)

    # --- 1. Class-based roles (always reliable) ---
    if "Button" in cls and clickable:
        return "button"
    if "EditText" in cls:
        return "input"
    if "ImageView" in cls:
        return "image"
    if "RadioButton" in cls:
        return "radio"
    if "SeekBar" in cls:
        return "slider"
    if "Spinner" in cls:
        return "dropdown"
    if "ProgressBar" in cls:
        return "progress"
    if "WebView" in cls:
        return "webview"
    if "RecyclerView" in cls or "ListView" in cls:
        return "list"

    # Switch/CheckBox: only if it is itself interactive (not a visual
    # indicator inside a FilterChip / compound button).
    if ("CheckBox" in cls or "Switch" in cls):
        if clickable or el.get("checkable", "") == "true":
            return "switch"

    # --- 2. Structural group membership ---
    group = _find_structural_siblings(el, root)
    if group is not None:
        has_checkbox_child = any(
            "CheckBox" in c.get("class", "") for c in el.iter()
        )
        text_count = sum(
            1 for c in el.iter() if c.get("text", "").strip()
        )

        # Chip: has CheckBox child
        is_selected_in_group = el.get("selected", "") == "true"
        effective_clickable = clickable or is_selected_in_group
        if effective_clickable and has_checkbox_child and text_count >= 1:
            return "chip"
        if effective_clickable and text_count >= 1:
            return "item"
        return "group_item"

    # --- 3. Clickable element inside a scroll — generic interactive item
    if clickable and in_scrollable and has_label:
        return "item"

    return None
