from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from typing import Optional

from . import config
from .device import get_device, log
from .device_errors import (
    DeviceUnreachable, is_device_unreachable, is_transient_device_loss)
from .models import UiNode


WIDGET_CLASSES = frozenset({
    "TextView", "Button", "EditText", "ImageView", "CheckBox",
    "Switch", "RadioButton", "SeekBar", "Spinner", "ProgressBar",
    "WebView", "RecyclerView", "ListView", "ScrollView",
    "HorizontalScrollView", "NestedScrollView",
    "ComposeView", "Toolbar", "TabLayout", "ViewPager",
    "GridView", "TableLayout", "TableRow", "LinearLayout",
    "FrameLayout", "RelativeLayout", "ConstraintLayout",
    "CoordinatorLayout", "AppBarLayout", "CardView",
})


def parse_bounds(bounds_str: str) -> tuple[int, int]:
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str)
    if not m:
        raise ValueError(f"Cannot parse bounds: {bounds_str}")
    x1, y1, x2, y2 = int(m[1]), int(m[2]), int(m[3]), int(m[4])
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def parse_bounds_rect(bounds_str: str) -> tuple[int, int, int, int]:
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str)
    if not m:
        raise ValueError(f"Cannot parse bounds: {bounds_str}")
    return int(m[1]), int(m[2]), int(m[3]), int(m[4])


def _bounds_equal(a: str, b: str) -> bool:
    return a == b


def _rects_overlap(a: str, b: str) -> bool:
    """True if two bounds rects intersect with a meaningful area.

    Touch-only (shared edge) is NOT an overlap. A degenerate (zero-area)
    rect never overlaps.
    """
    try:
        x1a, y1a, x2a, y2a = parse_bounds_rect(a)
        x1b, y1b, x2b, y2b = parse_bounds_rect(b)
    except ValueError:
        return False
    if x2a <= x1a or y2a <= y1a or x2b <= x1b or y2b <= y1b:
        return False
    ix = min(x2a, x2b) - max(x1a, x1b)
    iy = min(y2a, y2b) - max(y1a, y1b)
    if ix <= 0 or iy <= 0:
        return False
    return ix * iy >= 1


def _bounds_size(bounds: str) -> tuple[int, int]:
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
    if m:
        return (int(m[3]) - int(m[1]), int(m[4]) - int(m[2]))
    return (0, 0)


def _bounds_top_left(bounds: str) -> tuple[int, int]:
    """Return (y_band, x1) for sorting elements by visual position.

    y_band is the vertical centre floored to the nearest 30px so that
    elements on the same visual row sort together, then sorts
    left-to-right by x1 within each band.
    """
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
    if m:
        y1, x1, y2 = int(m[2]), int(m[1]), int(m[4])
        cy = (y1 + y2) // 2
        return (cy // 30, x1)
    return (0, 0)


def _bounds_overlap_ratio(a: str, b: str) -> float:
    """Overlap / min(a_area, b_area). 1.0 means one is fully inside the other."""
    m1 = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", a)
    m2 = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
    if not m1 or not m2:
        return 0.0
    ax1, ay1, ax2, ay2 = int(m1[1]), int(m1[2]), int(m1[3]), int(m1[4])
    bx1, by1, bx2, by2 = int(m2[1]), int(m2[2]), int(m2[3]), int(m2[4])
    ox1 = max(ax1, bx1)
    oy1 = max(ay1, by1)
    ox2 = min(ax2, bx2)
    oy2 = min(ay2, by2)
    if ox2 <= ox1 or oy2 <= oy1:
        return 0.0
    overlap = (ox2 - ox1) * (oy2 - oy1)
    a_area = (ax2 - ax1) * (ay2 - ay1)
    b_area = (bx2 - bx1) * (by2 - by1)
    min_area = min(a_area, b_area)
    return overlap / min_area if min_area > 0 else 0.0


def _is_semantic_node(el: ET.Element) -> bool:
    """True if this node carries information beyond being a layout wrapper.

    Concrete widget classes are always semantic.  Plain ``android.view.View``
    nodes are only semantic when they hold text, content-desc, resource-id,
    or have a non-default flag set to *true*.
    """
    cls = el.get("class", "")
    short_cls = cls.split(".")[-1] if cls else "View"
    if short_cls in WIDGET_CLASSES:
        return True
    if "View" not in cls:
        return True
    if el.get("text", "").strip():
        return True
    if el.get("content-desc", "").strip():
        return True
    if el.get("resource-id", "").strip():
        return True
    for attr in ("clickable", "scrollable", "checkable", "checked",
                 "focused", "selected", "long-clickable"):
        if el.get(attr, "") == "true":
            return True
    return False


def collapse_xml(root: ET.Element) -> ET.Element:
    """Return a collapsed copy of the XML view tree.

    Removes redundant layout wrappers, ghost children, overlapping icon
    duplicates, and clickable overlays so that the output is easier to
    read and more faithful to the actual UI structure.
    """
    def _is_icon_view(el: ET.Element) -> bool:
        cls = el.get("class", "")
        if "View" not in cls:
            return False
        return (bool(el.get("content-desc", "").strip())
                and not el.get("text", "").strip())

    def _has_clickable_overlay(children: list[ET.Element],
                                parent_bounds: str) -> int | None:
        for i, child in enumerate(children):
            if (child.get("clickable", "") == "true"
                    and _bounds_equal(child.get("bounds", ""), parent_bounds)
                    and _is_empty_overlay(child)):
                return i
        return None

    def _is_empty_overlay(child: ET.Element) -> bool:
        # Only a bare tap layer may be dropped: anything with children or a
        # label (text, content-desc, resource-id) stays as a normal node.
        if len(child) > 0:
            return False
        return not any(child.get(a, "").strip()
                       for a in ("text", "content-desc", "resource-id"))

    def _is_ghost(child: ET.Element, parent_bounds: str) -> bool:
        if not _bounds_equal(child.get("bounds", ""), parent_bounds):
            return False
        return not _is_semantic_node(child) and len(child) == 0

    def _is_overlapping_icon(kept: list[ET.Element],
                              child: ET.Element) -> bool:
        child_cls = child.get("class", "")
        if "View" not in child_cls:
            return False
        if child.get("text", "").strip():
            return False
        if child.get("content-desc", "").strip():
            return False
        if child.get("resource-id", "").strip():
            return False
        child_bounds = child.get("bounds", "")
        cw, ch = _bounds_size(child_bounds)
        child_area = cw * ch
        for existing in kept:
            if _bounds_overlap_ratio(child_bounds,
                                     existing.get("bounds", "")) > 0.5:
                ex_bounds = existing.get("bounds", "")
                ew, eh = _bounds_size(ex_bounds)
                existing_area = ew * eh
                if child_area > 0 and existing_area > 0:
                    size_ratio = (min(child_area, existing_area)
                                  / max(child_area, existing_area))
                    if size_ratio < 0.33:
                        continue
                return True
        return False

    def _collapse(el: ET.Element) -> ET.Element | None:
        cls = el.get("class", "")
        is_view = "android.view.View" in cls

        collapsed_children = []
        for child in el:
            cc = _collapse(child)
            if cc is not None:
                collapsed_children.append(cc)

        new_el = ET.Element(el.tag, attrib=el.attrib)

        # Rule 1 — Clickable overlay: propagate clickable up, remove overlay
        if el.get("clickable", "") != "true":
            overlay_idx = _has_clickable_overlay(collapsed_children,
                                                  el.get("bounds", ""))
            if overlay_idx is not None:
                overlay = collapsed_children.pop(overlay_idx)
                new_el.set("clickable", "true")
                if overlay.get("focusable", "") == "true":
                    new_el.set("focusable", "true")

        # Rule 2 — Remove ghost children (empty View duplicating parent bounds)
        filtered = [
            c for c in collapsed_children
            if not _is_ghost(c, new_el.get("bounds", ""))
        ]

        # Rule 3 — Deduplicate overlapping icon Views
        deduped: list[ET.Element] = []
        for child in filtered:
            if _is_overlapping_icon(deduped, child):
                continue
            deduped.append(child)
        filtered = deduped

        # Rule 4 — Merge icon View + Button pair into single Button
        icon_child: ET.Element | None = None
        button_child: ET.Element | None = None
        for child in filtered:
            if _is_icon_view(child):
                icon_child = child
            elif "Button" in child.get("class", ""):
                button_child = child
        if icon_child is not None and button_child is not None:
            icon_cd = icon_child.get("content-desc", "")
            if icon_cd and not button_child.get("text", "") \
                    and not button_child.get("content-desc", ""):
                button_child.set("content-desc", icon_cd)
            filtered.remove(icon_child)

        # Rule 5 — Remove leaf Views that carry no semantic information.
        # These are purely decorative Compose layout nodes (backgrounds,
        # spacers, icon containers) that inflate the tree with no value.
        filtered = [
            c for c in filtered
            if _is_semantic_node(c) or len(c) > 0
        ]

        # Sort siblings by visual position (top-to-bottom, left-to-right)
        # so the tree reads in natural screen order regardless of how the
        # underlying framework ordered the nodes.
        if len(filtered) > 1:
            filtered.sort(key=lambda c: _bounds_top_left(c.get("bounds", "")))

        new_el.extend(filtered)

        # Rule 6 — Collapse singleton View wrapper
        if is_view and len(filtered) == 1:
            child = filtered[0]
            child_cls = child.get("class", "")
            child_short = child_cls.split(".")[-1] if child_cls else "View"
            child_is_view = child_short in ("View", "ViewGroup") or child_cls == ""
            if not child_is_view:
                # Child is a concrete widget (TextView, Button, etc.) —
                # collapse the wrapper regardless of bounds.
                # Merge parent's flags onto the child so no information
                # about interactivity or selection state is lost.
                for attr in ("clickable", "focusable", "long-clickable",
                             "selected", "checkable", "checked", "scrollable",
                             "focused"):
                    if el.get(attr, "") == "true" and child.get(attr, "") != "true":
                        child.set(attr, "true")
                # 'enabled' is the one flag whose notable state is "false"
                # (disabled). Preserve a disabled wrapper on the child.
                if el.get("enabled", "") == "false":
                    child.set("enabled", "false")
                # Carry label/identity if the child lacks it so collapsing the
                # wrapper never drops text, content-desc, or resource-id.
                for attr in ("text", "content-desc", "resource-id"):
                    if el.get(attr) and not (child.get(attr) or "").strip():
                        child.set(attr, el.get(attr))
                if el.get("NAF", "") == "true":
                    child.set("NAF", "true")
                return child
            # Child is also a View wrapper — only collapse when parent has no
            # semantic value AND bounds match (preserves layout positioning).
            if not _is_semantic_node(el) and _bounds_equal(
                el.get("bounds", ""), child.get("bounds", "")
            ):
                return child

        return new_el

    ret = _collapse(root)
    return ret if ret is not None else root


class UiServerConflict(RuntimeError):
    """`uiautomator dump` cannot run while a uiautomator2 server holds the device."""


_warned_backend = False


def _ui_server_running(device) -> bool:
    """Asked only after a dump was killed: is a uiautomator2 server there?"""
    try:
        out = device.shell(
            "ps -A -o ARGS | grep '^app_process.*[c]om.github.uiautomator2.Console'",
            timeout=config.SHELL_TIMEOUT_FAST)
    except Exception:
        return False
    return "com.github.uiautomator2.Console" in (out or "")


def get_view_xml() -> str:
    global _warned_backend
    device = get_device()
    if config.UI_BACKEND == "server":
        from . import ui_server
        xml = ui_server.dump(device)
        if xml is not None:
            return xml
    elif config.UI_BACKEND != "dump" and not _warned_backend:
        _warned_backend = True
        log("WARNING", f"Unknown ANDROID_AUTOMATION_UI_BACKEND "
            f"'{config.UI_BACKEND}' (expected 'dump' or 'server'); using dump")
    max_attempts = 3
    errors: list[str] = []  # one entry per failed attempt, with the adb/uiautomator text
    last_exc: BaseException | None = None
    transient_retries = 0  # "offline"/"no devices": at most 2 retries, 1 s apart
    attempt = -1
    while attempt < max_attempts - 1:
        attempt += 1
        try:
            # One shell call per attempt. The rm guarantees that a failed dump
            # cannot leave the previous screen's file for the cat to return.
            result = device.shell(
                "rm -f /data/local/tmp/ui.xml; "
                "uiautomator dump /data/local/tmp/ui.xml; "
                "cat /data/local/tmp/ui.xml",
                timeout=config.SHELL_TIMEOUT_UI_DUMP + config.SHELL_TIMEOUT_CAT,
            )
            xml_start = result.find("<?xml") if result else -1
            if xml_start >= 0:
                return result[xml_start:]
            if (result and re.search(r"(?m)^Killed\b", result)
                    and _ui_server_running(device)):
                raise UiServerConflict(
                    f"uiautomator dump was killed because a uiautomator2 server is running "
                    f"on {device.serial}: another session using "
                    "ANDROID_AUTOMATION_UI_BACKEND=server, or one left over. Fix: use the "
                    "same backend in every session sharing this device, or release the "
                    "device in the other session, then retry. If no session owns it: "
                    f"adb -s {device.serial} shell pkill -f com.github.uiautomator2.Console")
            errors.append(
                f"attempt {attempt + 1}: empty or non-XML result: "
                f"{result[:120] if result else '(empty)'}"
            )
        except UiServerConflict:
            raise
        except Exception as exc:
            if (is_transient_device_loss(exc) and transient_retries < 2):
                # A reconnecting device can report offline for a moment (#44).
                transient_retries += 1
                attempt -= 1  # does not use up a generic attempt
                time.sleep(1)
                continue
            if is_device_unreachable(exc):
                # Fast path (#44): the device is gone, retrying only wastes time.
                raise DeviceUnreachable(
                    f"device unreachable: {type(exc).__name__}: {exc}") from exc
            last_exc = exc
            errors.append(f"attempt {attempt + 1}: {type(exc).__name__}: {exc}")
        if attempt < max_attempts - 1:
            time.sleep(2 ** attempt)
    raise RuntimeError(
        f"Failed to dump view tree after {max_attempts} attempts: " + "; ".join(errors)
    ) from last_exc


def find_in_xml(xml_str: str, key: str, value: str) -> list[ET.Element]:
    root = ET.fromstring(xml_str)
    results: list[ET.Element] = []
    attr_map = {
        "id": "resource-id",
        "text": "text",
        "content_desc": "content-desc",
    }
    attr = attr_map.get(key, key)
    for el in root.iter():
        if el.get(attr, "") == value:
            results.append(el)
    return results


def find_clickable_ancestor(el: ET.Element, root: ET.Element) -> ET.Element | None:
    parent_map = {c: p for p in root.iter() for c in p}
    current = el
    while current is not None:
        if current.get("clickable", "") == "true":
            return current
        current = parent_map.get(current)
    return None


def collect_child_text(el: ET.Element, max_chars: int = 80) -> list[str]:
    texts: list[str] = []
    seen: set[str] = set()
    total = 0
    for child in el.iter():
        t = (child.get("text") or "").strip()
        if t and t not in seen:
            seen.add(t)
            texts.append(t)
            total += len(t)
            if total >= max_chars:
                break
    return texts


def get_view_xml_collapsed() -> str:
    """Return a collapsed version of the current view hierarchy XML.

    Collapsing removes redundant wrappers, ghost nodes, overlapping icon
    duplicates, and clickable overlays — the result is a cleaner tree
    that is easier to read and more faithful to the actual UI structure.
    """
    return collapse_view_xml(get_view_xml())


def collapse_view_xml(raw: str) -> str:
    """The collapsed form of an already-dumped view hierarchy XML string."""
    root = ET.fromstring(raw)
    collapsed = collapse_xml(root)
    return ET.tostring(collapsed, encoding="unicode")


# ---------------------------------------------------------------------------
# UiNode builder — structured UI tree with semantic types
# ---------------------------------------------------------------------------

def _android_to_ui_type(el: ET.Element, role: str | None) -> str:
    """Map an Android XML element to our semantic UiNode type."""
    cls = el.get("class", "")
    short = cls.split(".")[-1] if cls else ""
    if not short:
        return "View"

    clickable = el.get("clickable", "") == "true"
    scrollable = el.get("scrollable", "") == "true"

    # System layout containers
    if short in ("ComposeView", "FrameLayout", "LinearLayout",
                 "RelativeLayout", "ConstraintLayout", "CoordinatorLayout",
                 "Toolbar", "TabLayout", "ViewPager", "CardView",
                 "AppBarLayout", "NestedScrollView"):
        return "Container"

    # Concrete widgets → our semantic types
    mapping = {
        "TextView": "Text",
        "Button": "Button",
        "EditText": "Input",
        "ImageView": "Image",
        "RadioButton": "Radio",
        "SeekBar": "Slider",
        "Spinner": "Dropdown",
        "ProgressBar": "Progress",
        "WebView": "WebView",
        "RecyclerView": "List",
        "ListView": "List",
        "ScrollView": "ScrollView",
        "HorizontalScrollView": "ScrollView",
    }
    if short in mapping:
        return mapping[short]

    # CheckBox / Switch: only "Switch" if interactive
    if short in ("CheckBox", "Switch"):
        if clickable or el.get("checkable", "") == "true":
            return "Switch"
        return "CheckBox"

    # Generic View — use inferred role
    if role:
        role_map = {
            "chip": "Chip",
            "button": "Button",
            "fab": "Button",
            "switch": "Switch",
            "input": "Input",
            "image": "Image",
            "slider": "Slider",
            "dropdown": "Dropdown",
            "progress": "Progress",
            "webview": "WebView",
            "list": "List",
            "tab": "Tab",
            "nav_item": "NavItem",
        }
        if role in role_map:
            return role_map[role]

    if scrollable:
        return "ScrollContainer"
    if short == "View" and len(el) > 0:
        return "Container"

    return "View"


def _children_form_group(children: list[UiNode]) -> bool:
    """True if 2+ children share the same type — they form a structural group."""
    if len(children) < 2:
        return False
    type_counts: dict[str, int] = {}
    for c in children:
        type_counts[c.type] = type_counts.get(c.type, 0) + 1
    return any(count >= 2 for count in type_counts.values())


def _hint_from_role(el: ET.Element, role: str | None) -> str:
    """Extra contextual hint for the UiNode."""
    if role == "nav_item":
        return "nav"
    return ""


def _build_ui_node(el: ET.Element, root: ET.Element) -> UiNode:
    """Recursively build a UiNode tree with semantic type mapping."""
    role = _infer_role_lazy(el, root)
    ui_type = _android_to_ui_type(el, role)
    clickable = el.get("clickable", "") == "true"
    bounds = el.get("bounds", "")

    node = UiNode(
        type=ui_type,
        bounds=bounds,
        text=el.get("text", ""),
        content_desc=el.get("content-desc", ""),
        clickable=clickable,
        selected=el.get("selected", "") == "true",
        scrollable=el.get("scrollable", "") == "true",
        checkable=el.get("checkable", "") == "true",
        checked=el.get("checked", "") == "true",
        focused=el.get("focused", "") == "true",
        enabled=el.get("enabled", "") != "false",
        resource_id=el.get("resource-id", ""),
        naf=el.get("NAF", "") == "true",
        virtual=el.get("virtual", "") == "true",
        hint=_hint_from_role(el, role),
    )

    for child in el:
        if child.tag == "node":
            node.children.append(_build_ui_node(child, root))

    # If this node's children form a structural group and it isn't already
    # a named container, mark it as one.
    if _children_form_group(node.children) and ui_type in ("View", "Container"):
        node.type = "Container"

    # Synthesize clickable for selected tabs — Android marks the active
    # tab as clickable="false" but it IS still interactive.
    if not node.clickable and node.selected and role in ("item", "group_item"):
        node.clickable = True

    return node


def _trim_infrastructure(node: UiNode) -> UiNode:
    """Trim system-level containers from the tree root.

    Walks down through single-child Container/View chains (system decor,
    content host, ComposeView, etc.) to find the first meaningful app
    content container.  If the result splits into status_bar + meaningful
    sections, the status bar is dropped.
    """
    current = node

    # Walk down any single-child Container/View chain — these are always
    # wrappers (decor, host, ComposeView, Box) with no app content.
    while len(current.children) == 1 and current.children[0].type in ("Container", "View"):
        current = current.children[0]

    # Strip status bar when it is a sibling of the real app sections.
    if current.children and _is_status_bar(current.children[0]):
        meaningful = [c for c in current.children if not _is_status_bar(c)]
        if meaningful:
            for i, sect in enumerate(meaningful):
                while len(sect.children) == 1 and sect.children[0].type in ("Container", "View"):
                    sect = sect.children[0]
                meaningful[i] = sect
            current.children = meaningful

    # If we ended up with a single child again after stripping, flatten.
    while len(current.children) == 1 and current.children[0].type in ("Container", "View"):
        current = current.children[0]

    return current


def _is_status_bar(node: UiNode) -> bool:
    """True if this looks like a system status bar."""
    if not node.bounds:
        return False
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.bounds)
    if not m:
        return False
    h = int(m[4]) - int(m[2])
    return h <= 200 and (
        node.resource_id == "android:id/statusBarBackground" or
        (node.type == "View" and h <= 128 and node.bounds.startswith("[0,0]["))
    )


def build_ui_tree(root: ET.Element) -> UiNode:
    """Build a UiNode tree with semantic type mapping from an XML root."""

    def _assign_ids(node: UiNode, path: str):
        node.id = path
        for i, child in enumerate(node.children):
            child_path = f"{path}.{i + 1}" if path else str(i + 1)
            _assign_ids(child, child_path)

    tree = _build_ui_node(root, root)
    tree = _trim_infrastructure(tree)
    _assign_ids(tree, "")
    _assign_z_and_overlaps(tree)
    return tree


def _assign_z_and_overlaps(tree: UiNode) -> None:
    """Assign a pre-order draw-order hint and flag overlapping siblings.

    The a11y tree does NOT expose a real z-index. `z_index` is a derived
    pre-order counter (later siblings get higher values), which matches
    draw order in the View system's default case but is only a hint for
    Compose (zIndex can reorder drawing without reordering the tree).
    """
    counter = [0]

    def walk(node: UiNode):
        node.z_index = counter[0]
        counter[0] += 1
        for c in node.children:
            walk(c)

    walk(tree)
    _detect_sibling_overlaps(tree)


def _detect_sibling_overlaps(node: UiNode) -> None:
    """Flag direct siblings whose bounds intersect.

    `above=True` on the later-drawn sibling (higher z_index). Used by the
    AI to disambiguate floating buttons / overlays over cards.
    """
    children = node.children
    for i in range(len(children)):
        for j in range(i + 1, len(children)):
            a, b = children[i], children[j]
            if a.bounds and b.bounds and _rects_overlap(a.bounds, b.bounds):
                top, bottom = (a, b) if a.z_index >= b.z_index else (b, a)
                if len(top.overlaps) < 4:
                    top.overlaps.append({"with": bottom.id, "above": True})
                if len(bottom.overlaps) < 4:
                    bottom.overlaps.append({"with": top.id, "above": False})
    for c in children:
        _detect_sibling_overlaps(c)


def attach_window_z(tree: UiNode, window_z: int | None) -> None:
    """Attach the (real) WindowManager z-position to every node.

    A single uiautomator dump captures one active window, so the value is
    uniform across the tree — but it tells the AI the window sits at that
    z in the global window stack (dialogs rank above the base activity).
    """
    def walk(node: UiNode):
        node.window_z = window_z
        for c in node.children:
            walk(c)

    walk(tree)


# ---------------------------------------------------------------------------
# Markdown renderer (from UiNode tree)
# ---------------------------------------------------------------------------

def _ui_node_to_md(node: UiNode, depth: int, lines: list[str]):
    indent = "  " * depth
    parts = [f"[{node.id}]", node.type, node.bounds]

    if node.resource_id:
        parts.append(f"#{node.resource_id}")
    text = node.text
    if node.clickable and not text and not node.content_desc:
        child_texts = [c.text for c in node.children if c.text.strip()]
        if child_texts:
            text = " | ".join(child_texts)
    if text:
        parts.append(f'"{text}"')
    if node.content_desc and node.content_desc != text:
        parts.append(f'(desc="{node.content_desc}")')

    flags = []
    if node.clickable:
        flags.append("clickable")
    if node.checkable:
        flags.append("checkable")
        flags.append("checked" if node.checked else "unchecked")
    if node.hint:
        flags.append(node.hint)
    if not node.enabled:
        flags.append("disabled")
    if node.scrollable:
        flags.append("scrollable")
    if node.focused:
        flags.append("focused")
    if node.selected:
        flags.append("selected")
    if node.naf:
        flags.append("naf")
    if node.virtual:
        flags.append("virtual")
    if node.window_z is not None:
        flags.append(f"win_z={node.window_z}")
    if node.z_index:
        flags.append(f"z={node.z_index}")
    for ov in node.overlaps:
        flags.append(f"overlaps {ov['with']}" + ("↑" if ov["above"] else "↓"))

    if flags:
        parts.append(f"({' , '.join(flags)})")

    lines.append(f"{indent}- {' '.join(parts)}")
    for child in node.children:
        _ui_node_to_md(child, depth + 1, lines)


def xml_to_ui_tree(xml_str: str, *, collapse: bool = True) -> UiNode:
    """Parse XML, optionally collapse, and return a UiNode tree."""
    root = ET.fromstring(xml_str)
    if collapse:
        root = collapse_xml(root)
    return build_ui_tree(root)


def xml_to_markdown(xml_str: str, *, collapse: bool = True,
                    window_z: int | None = None) -> str:
    root = ET.fromstring(xml_str)
    if collapse:
        root = collapse_xml(root)
    tree = build_ui_tree(root)
    if window_z is not None:
        attach_window_z(tree, window_z)
    lines: list[str] = ["## View Tree", ""]
    # Skip the roowhen it's a full-screen Container — its children
    # become the top-level items.
    if tree.type == "Container" and tree.bounds and _is_full_screen(tree.bounds):
        for child in tree.children:
            _ui_node_to_md(child, 0, lines)
        return "\n".join(lines)
    _ui_node_to_md(tree, 0, lines)
    return "\n".join(lines)


def _is_full_screen(bounds: str) -> bool:
    """True if bounds span from (0,0) to a typical screen size."""
    if not bounds:
        return False
    m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
    if not m:
        return False
    return int(m[1]) == 0 and int(m[2]) == 0


def _ui_node_to_dict(node: UiNode) -> dict:
    """Serialize a UiNode tree to a plain dict for JSON output."""
    bounds = node.bounds
    d: dict = {
        "id": node.id,
        "type": node.type,
        "bounds": bounds,
    }
    if bounds:
        try:
            cx, cy = parse_bounds(bounds)
            x1, y1, x2, y2 = parse_bounds_rect(bounds)
            d["bounds"] = {
                "x": x1, "y": y1,
                "width": x2 - x1, "height": y2 - y1,
                "centerX": cx, "centerY": cy,
            }
        except ValueError:
            pass
    if node.text:
        d["text"] = node.text
    if node.content_desc:
        d["contentDescription"] = node.content_desc
    if node.resource_id:
        d["resourceId"] = node.resource_id
    if node.hint:
        d["hint"] = node.hint
    if node.z_index:
        d["zIndex"] = node.z_index
    if node.naf:
        d["naf"] = True
    if node.virtual:
        d["virtual"] = True
    if node.window_z is not None:
        d["windowZ"] = node.window_z
    if node.overlaps:
        d["overlaps"] = list(node.overlaps)
    for attr in ("clickable", "selected", "scrollable", "checkable",
                 "checked", "focused", "enabled"):
        val = getattr(node, attr)
        if attr == "enabled":
            if not val:
                d[attr] = False
        elif val:
            d[attr] = True
    if node.children:
        d["children"] = [_ui_node_to_dict(c) for c in node.children]
    return d


def xml_to_compose_tree(root: ET.Element, *, collapse: bool = True,
                        window_z: int | None = None) -> dict:
    if collapse:
        root = collapse_xml(root)
    tree = build_ui_tree(root)
    if window_z is not None:
        attach_window_z(tree, window_z)
    return _ui_node_to_dict(tree)


def _infer_role_lazy(el: ET.Element, root: ET.Element) -> str | None:
    from . import elements as _el
    return _el.infer_role(el, root)
