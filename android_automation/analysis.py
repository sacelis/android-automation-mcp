from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET

from . import config
from .device import get_device, cached_activity
from .view_tree import get_view_xml, parse_bounds_rect, find_clickable_ancestor
from .elements import element_to_info, infer_role, has_scrollable_ancestor
from .window import get_window_info, get_viewport, get_display

_APP_WINDOW_TYPES = config.APP_WINDOW_TYPES
_SYSTEM_PACKAGES = config.SYSTEM_PACKAGES


def analyze_tree_overflow(root: ET.Element) -> list[dict]:
    overflows: list[dict] = []

    def _walk(el: ET.Element):
        pb = el.get("bounds", "")
        if not pb:
            for child in el:
                if child.tag == "node":
                    _walk(child)
            return

        pm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", pb)
        if not pm:
            for child in el:
                if child.tag == "node":
                    _walk(child)
            return

        px1, py1, px2, py2 = int(pm[1]), int(pm[2]), int(pm[3]), int(pm[4])
        ph = py2 - py1
        pw = px2 - px1
        if ph <= 0 or pw <= 0:
            return

        children = [c for c in el if c.tag == "node"]
        if not children:
            return

        min_top = py2
        max_bottom = py1
        min_left = px2
        max_right = px1
        hidden_above: list[str] = []
        hidden_below: list[str] = []
        hidden_left: list[str] = []
        hidden_right: list[str] = []
        visible: list[str] = []

        for child in children:
            cb = child.get("bounds", "")
            if not cb:
                continue
            cm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", cb)
            if not cm:
                continue
            cx1, cy1, cx2, cy2 = int(cm[1]), int(cm[2]), int(cm[3]), int(cm[4])
            if cx2 <= cx1 or cy2 <= cy1:
                continue

            if cy1 < min_top:
                min_top = cy1
            if cy2 > max_bottom:
                max_bottom = cy2
            if cx1 < min_left:
                min_left = cx1
            if cx2 > max_right:
                max_right = cx2

            c_text = child.get("text", "") or child.get("content-desc", "")
            c_cls = child.get("class", "").split(".")[-1] if child.get("class") else "View"
            label = f"{c_cls} \"{c_text[:30]}\""

            in_view = True
            if cy1 < py1 - 2:
                hidden_above.append(label)
                in_view = False
            if cy2 > py2 + 2:
                hidden_below.append(label)
                in_view = False
            if cx1 < px1 - 2:
                hidden_left.append(label)
                in_view = False
            if cx2 > px2 + 2:
                hidden_right.append(label)
                in_view = False
            if in_view:
                visible.append(label)

        overflow_top = py1 - min_top
        overflow_bottom = max_bottom - py2
        overflow_left = px1 - min_left
        overflow_right = max_right - px2
        total = max(overflow_top, 0) + max(overflow_bottom, 0) + max(overflow_left, 0) + max(overflow_right, 0)

        if total >= 5:
            p_cls = el.get("class", "").split(".")[-1] if el.get("class") else "View"
            scr = el.get("scrollable", "")
            is_scrollable = scr == "true" or p_cls.lower() in config.SCROLLABLE_CLASSES
            overflows.append({
                "class": p_cls,
                "bounds": pb,
                "heightPx": ph,
                "widthPx": pw,
                "overflowPx": max(overflow_top, 0, overflow_bottom, 0, overflow_left, 0, overflow_right, 0),
                "overflow": {
                    "top": max(overflow_top, 0),
                    "bottom": max(overflow_bottom, 0),
                    "left": max(overflow_left, 0),
                    "right": max(overflow_right, 0),
                },
                "contentExtent": {
                    "top": min_top, "bottom": max_bottom,
                    "left": min_left, "right": max_right,
                },
                "hiddenAbove": hidden_above,
                "hiddenBelow": hidden_below,
                "hiddenLeft": hidden_left,
                "hiddenRight": hidden_right,
                "visibleChildren": visible,
                "hasScrollMechanism": is_scrollable,
            })

        for child in children:
            _walk(child)

    _walk(root)
    overflows.sort(key=lambda o: -o["overflowPx"])
    return overflows


def build_tree_summary(root: ET.Element) -> dict:
    summary: dict = {}
    if root.tag == "hierarchy":
        w = root.get("width", "")
        h = root.get("height", "")
        if not w or not h:
            first = root.find(".//node") or root.find("node")
            if first is not None:
                b = first.get("bounds", "")
                m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
                if m:
                    w = str(int(m[3]) - int(m[1]))
                    h = str(int(m[4]) - int(m[2]))
        summary["resolution"] = f"{w}x{h}" if w and h else ""

    overflows = analyze_tree_overflow(root)
    if overflows:
        summary["overflowContainers"] = overflows
        top_ov = overflows[0]
        edges = []
        for edge in ("top", "bottom", "left", "right"):
            px = top_ov.get("overflow", {}).get(edge, 0)
            if px > 0:
                edges.append(f"{edge}={px}px")
        summary["overflowHint"] = f"{len(overflows)} container(s) overflow ({', '.join(edges)})"
    else:
        summary["overflowHint"] = "No overflow detected"

    scrollable_containers = []
    for el in root.iter():
        if el.tag != "node":
            continue
        scr = el.get("scrollable", "")
        cls = (el.get("class", "") or "").split(".")[-1] or "View"
        is_scroll_class = cls.lower() in config.SCROLLABLE_CLASSES
        if scr == "true" or is_scroll_class:
            b = el.get("bounds", "")
            bm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
            if bm:
                h = int(bm[4]) - int(bm[2])
                if h > 20:
                    scrollable_containers.append({
                        "class": cls,
                        "bounds": b,
                        "height": h,
                        "scrollableAttr": scr == "true",
                        "hasOverflow": any(o.get("bounds") == b for o in overflows),
                    })
    if scrollable_containers:
        summary["scrollableContainers"] = scrollable_containers
        no_ov = [s for s in scrollable_containers if not s["hasOverflow"]]
        if no_ov:
            summary["scrollableNoOverflow"] = no_ov
        summary["likelyScrollable"] = True
    else:
        summary["likelyScrollable"] = any(o.get("hasScrollMechanism") for o in overflows) if overflows else False

    content_bottom = 0
    first_node = root[0] if len(root) > 0 and root.tag == "hierarchy" else root
    root_bounds = first_node.get("bounds", "")
    if root_bounds:
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", root_bounds)
        if m:
            content_bottom = int(m[4])

    summary["contentExtent"] = {"bottom": content_bottom}

    viewport = get_viewport()
    summary["viewport"] = viewport
    viewport_bottom = viewport.get("y", 0) + viewport.get("h", 0)
    if content_bottom > viewport_bottom:
        summary["clippedPx"] = content_bottom - viewport_bottom
        summary["clippedHint"] = (
            f"Content extends {summary['clippedPx']}px past viewport bottom "
            "(nav bar or window edge)"
        )

    try:
        winfo = get_window_info()
        if "error" not in winfo:
            top = winfo.get("topWindow")
            if top:
                summary["dialog"] = top.get("isDialog", False)
                summary["dialogSignals"] = top.get("dialogSignals", [])
                summary["topWindowType"] = top.get("type", "")
                summary["topWindowPackage"] = top.get("package", "")
                summary["imeVisible"] = winfo.get("imeVisible", False)
                app_windows = [w for w in winfo.get("windows", [])
                               if w.get("type") in _APP_WINDOW_TYPES and w.get("visible")
                               and w.get("package", "") not in _SYSTEM_PACKAGES]
                if len(app_windows) > 1:
                    summary["windowsBehind"] = [
                        {"package": w["package"], "type": w["type"], "isDialog": w["isDialog"]}
                        for w in app_windows[1:]
                    ]
    except Exception:
        pass

    try:
        crops = analyze_cropping(root)
        if crops:
            summary["cropping"] = {"detected": True, "findings": crops,
                                   "hardClips": [c for c in crops if c["cropType"] == "hard"],
                                   "softClips": [c for c in crops if c["cropType"] == "soft"]}
        else:
            summary["cropping"] = {"detected": False}
    except Exception:
        summary["cropping"] = {"detected": False, "error": str(Exception)}

    try:
        dpi = 420
        spacing = analyze_spacing(root, dpi)
        notable = [
            s for s in spacing
            if (s.get("childCount", 0) >= 3
                and not all(g.get("px", 0) == 0 for g in s.get("gaps", {}).values())
                and not s.get("class", "") in ("FrameLayout",))
        ]
        if notable:
            summary["spacingIssues"] = notable
    except Exception:
        pass

    try:
        a11y_gaps = analyze_accessibility_gaps(root)
        if a11y_gaps:
            summary["accessibilityGaps"] = {
                "count": len(a11y_gaps),
                "errors": [g for g in a11y_gaps if g["severity"] == "error"],
                "warnings": [g for g in a11y_gaps if g["severity"] == "warn"],
            }
    except Exception:
        pass

    try:
        uniform = analyze_sibling_uniformity(root)
        if uniform:
            summary["uniformGroups"] = uniform
    except Exception:
        pass

    return summary


def summary_to_markdown(summary: dict) -> str:
    lines: list[str] = []

    if summary.get("dialog"):
        signals = ", ".join(summary.get("dialogSignals", []))
        lines.append(f"- Dialog: **yes** ({signals})")
    else:
        lines.append("- Dialog: no")

    if summary.get("likelyScrollable"):
        hint = summary.get("overflowHint", "")
        lines.append(f"- Scroll: **yes** \u2014 {hint}")
    else:
        lines.append("- Scroll: no overflow detected")

    if summary.get("clippedPx"):
        lines.append(f"- Clip: **{summary['clippedPx']}px** at bottom \u2014 {summary.get('clippedHint', '')}")

    if summary.get("imeVisible"):
        lines.append("- IME: keyboard is **visible**")

    cropping = summary.get("cropping", {})
    if cropping.get("detected"):
        hard = cropping.get("hardClips", [])
        soft = cropping.get("softClips", [])
        if hard:
            lines.append(f"- Crop: **{len(hard)} HARD clip(s)** \u2014 content off-screen")
        if soft:
            lines.append(f"- Crop: **{len(soft)} soft clip(s)** \u2014 overflow without scroll mechanism")
    else:
        lines.append("- Crop: none detected")

    if not lines:
        return ""

    lines.insert(0, "## Screen Summary")
    lines.append("")
    return "\n".join(lines) + "\n"


def diagnose_ui(root: ET.Element) -> str:
    lines: list[str] = []
    summary = build_tree_summary(root)
    winfo = get_window_info()
    viewport = summary.get("viewport", {})

    lines.append("# UI Diagnosis Report\n")

    activity = cached_activity()
    lines.append(f"**Activity:** `{activity}`\n")

    vp_w = viewport.get("w", "?")
    vp_h = viewport.get("h", "?")
    vp_x = viewport.get("x", 0)
    vp_y = viewport.get("y", 0)
    lines.append(f"**Viewport:** {vp_w}\u00d7{vp_h}px (offset {vp_x},{vp_y})\n")

    lines.append("## \U0001fa9f Dialog / Window\n")
    if summary.get("dialog"):
        signals = summary.get("dialogSignals", [])
        lines.append(f"- **Dialog detected:** YES ({', '.join(signals)})")
        lines.append(f"- **Type:** `{summary.get('topWindowType', '?')}`")
        behind = summary.get("windowsBehind", [])
        if behind:
            behind_str = ", ".join(f"`{w['package']}` ({w['type']})" for w in behind)
            lines.append(f"- **Windows behind:** {behind_str}")
    else:
        lines.append("- **Dialog detected:** no")
        lines.append(f"- **Top window:** `{summary.get('topWindowPackage', '?')}` ({summary.get('topWindowType', '?')})")
    lines.append("")

    lines.append("## \U0001f4dc Scroll & Overflow\n")
    overflows = summary.get("overflowContainers", [])
    if overflows:
        lines.append(f"- **Containers with overflow:** {len(overflows)}")
        for i, ov in enumerate(overflows, 1):
            cls = ov.get("class", "View")
            bounds = ov.get("bounds", "")
            edges = ov.get("overflow", {})
            edge_str = ", ".join(f"{e}={edges[e]}px" for e in ("top", "bottom", "left", "right") if edges.get(e, 0) > 0)
            lines.append(f"  {i}. `{cls}` {bounds} \u2014 overflow: {edge_str}")
            for edge, key in [("\u25b2", "hiddenAbove"), ("\u25bc", "hiddenBelow"),
                              ("\u25c4", "hiddenLeft"), ("\u25ba", "hiddenRight")]:
                hidden = ov.get(key, [])
                if hidden:
                    lines.append(f"     {edge} hidden: {', '.join(hidden[:3])}")
            visible = ov.get("visibleChildren", [])
            if visible:
                lines.append(f"     \u2713 visible: {len(visible)} children in view")
        for ov in overflows:
            cls = ov.get("class", "")
            has_scroll = ov.get("hasScrollMechanism", False)
            if has_scroll:
                lines.append(f"  - `{cls}` IS scrollable")
            else:
                lines.append(f"  - `{cls}` is NOT scrollable \u2014 content clipped/inaccessible")
    else:
        lines.append("- **No overflow detected** \u2014 content fits within its containers")
    lines.append("")

    scrollable_no_overflow = summary.get("scrollableNoOverflow", [])
    if scrollable_no_overflow:
        lines.append(f"- \u26a0\ufe0f **{len(scrollable_no_overflow)} scrollable container(s)** with no visible overflow")
        lines.append("- \U0001f50d Auto-exploring scroll content (3 steps)...")
        try:
            initial_labels = []
            for el in root.iter():
                if el.tag == "node":
                    t = (el.get("text", "") or el.get("content-desc", "")).strip()
                    if t:
                        initial_labels.append(t)

            explore = explore_scroll(max_scrolls=3, direction="down", percentage=0.6)
            lines.append(f"- **Scrolls performed:** {explore.get('scrollsPerformed', 0)}")
            reached = explore.get('reachedEnd', False)
            end_status = 'yes' if reached else 'no \u2014 more content may exist'
            lines.append(f"- **Reached end:** {end_status}")

            es = explore.get("summary", {})
            all_labs = es.get('allLabels', [])
            discovered = [l for l in all_labs if l not in initial_labels]
            lines.append(f"- **Initially visible:** {len(initial_labels)} labels")
            if discovered:
                lines.append(f"- **Discovered by scrolling:** {len(discovered)} items")
                # Check clickability of discovered items
                try:
                    post_xml = get_view_xml()
                    post_root = ET.fromstring(post_xml)
                    parent_map = {c: p for p in post_root.iter() if p.tag == "node"
                                  for c in p if c.tag == "node"}
                    seen = set()
                    for el in post_root.iter():
                        if el.tag != "node":
                            continue
                        t = (el.get("text", "") or el.get("content-desc", "")).strip()
                        if t not in discovered or t in seen:
                            continue
                        seen.add(t)
                        clk = el.get("clickable", "") == "true"
                        ena = el.get("enabled", "") == "false"
                        current = parent_map.get(el)
                        while not clk and current is not None:
                            clk = current.get("clickable", "") == "true"
                            ena = ena or current.get("enabled", "") == "false"
                            current = parent_map.get(current)
                        is_edit = "EditText" in (el.get("class", "") or "")
                        flags = []
                        if clk:
                            flags.append("TAP")
                        if ena:
                            flags.append("OFF")
                        if is_edit:
                            flags.append("INPUT")
                        flag_s = f" [{', '.join(flags)}]" if flags else ""
                        lines.append(f'  - "{t}"{flag_s}')
                except Exception:
                    pass

            for step in explore.get("scrollSteps", []):
                new_labs = step.get("newLabels", [])
                if new_labs:
                    lines.append(f"  - Step {step['step']}: +{step.get('newElements', 0)} new \u2014 {', '.join(new_labs[:8])}")
                elif step.get('reachedEnd'):
                    lines.append(f"  - Step {step['step']}: reached end")

            lines.append(f"- **Total content:** {es.get('labeledElements', 0)} labels | {es.get('editTexts', 0)} inputs | {es.get('clickables', 0)} clickables")
        except Exception as exc:
            lines.append(f"- \u274c Auto-explore failed: {exc}")
        lines.append("")

    viewport_bottom = viewport.get("y", 0) + viewport.get("h", 0)
    clipped = summary.get("clippedPx", 0)
    content_bottom_val = summary.get("contentExtent", {}).get("bottom", 0)
    if clipped:
        lines.append(f"- \u26a0\ufe0f **Content clipped:** {clipped}px extends past viewport bottom ({viewport_bottom}px)")
        lines.append(f"  Content ends at y={content_bottom_val}, visible area ends at y={viewport_bottom}")
    else:
        lines.append(f"- Content fits within viewport (content bottom={content_bottom_val}, viewport bottom={viewport_bottom})")
    lines.append("")

    lines.append("## \U0001f4ca Layout Statistics\n")
    total_elements = 0
    clickable_count = 0
    text_elements = 0
    edittext_count = 0
    image_count = 0
    no_label_clickables = 0
    ghost_buttons = 0
    element_types: dict[str, int] = {}
    max_depth = 0

    def _walk_stats(el: ET.Element, depth: int):
        nonlocal total_elements, clickable_count, text_elements, edittext_count
        nonlocal image_count, no_label_clickables, ghost_buttons, max_depth
        total_elements += 1
        max_depth = max(max_depth, depth)

        cls = el.get("class", "").split(".")[-1] if el.get("class") else "View"
        element_types[cls] = element_types.get(cls, 0) + 1

        if el.get("clickable", "") == "true":
            clickable_count += 1
            has_label = bool(el.get("text", "") or el.get("content-desc", ""))
            if not has_label:
                child_text = " ".join(
                    c.get("text", "") or c.get("content-desc", "") for c in el
                ).strip()
                if not child_text:
                    no_label_clickables += 1

        if el.get("text", "") or el.get("content-desc", ""):
            text_elements += 1
        if cls == "EditText":
            edittext_count += 1
        if cls == "ImageView":
            image_count += 1
        if cls == "Button" and el.get("bounds", "") == "[54,128][54,128]":
            ghost_buttons += 1

        for child in el:
            _walk_stats(child, depth + 1)

    _walk_stats(root, 0)

    lines.append(f"- **Total elements:** {total_elements}")
    lines.append(f"- **Tree depth:** {max_depth}")
    lines.append(f"- **Clickable targets:** {clickable_count}")
    if no_label_clickables:
        lines.append(f"- \u26a0\ufe0f **Unlabeled clickables:** {no_label_clickables} (no text or content-desc)")
    lines.append(f"- **Text elements:** {text_elements}")
    lines.append(f"- **Text inputs:** {edittext_count}")
    lines.append(f"- **Images:** {image_count}")
    if ghost_buttons:
        lines.append(f"- **Ghost buttons (Compose):** {ghost_buttons} \u2014 Compose accessibility bridge")
    lines.append("")

    top_types = sorted(element_types.items(), key=lambda x: -x[1])[:8]
    lines.append("**Element type breakdown:**")
    for c, count in top_types:
        lines.append(f"  - `{c}`: {count}")
    lines.append("")

    if winfo.get("imeVisible"):
        lines.append("- \u2328\ufe0f **Keyboard is visible**")
    lines.append("")

    lines.append("## \u267f Accessibility\n")
    with_desc = []
    images_no_desc = 0

    def _a11y_walk(el: ET.Element):
        nonlocal images_no_desc
        cd = el.get("content-desc", "")
        cls = el.get("class", "").split(".")[-1] if el.get("class") else ""
        if cd:
            with_desc.append(f"  - `{cls}`: \"{cd[:60]}\"")
        if cls == "ImageView" and not cd:
            images_no_desc += 1
        for child in el:
            _a11y_walk(child)

    _a11y_walk(root)

    if with_desc:
        lines.append(f"**{len(with_desc)} elements with content descriptions:**")
        lines.extend(with_desc[:10])
        if len(with_desc) > 10:
            lines.append(f"  ... and {len(with_desc) - 10} more")
    else:
        lines.append("- \u26a0\ufe0f **No content descriptions found** \u2014 screen has no accessibility labels")

    if images_no_desc:
        lines.append(f"- \u26a0\ufe0f **{images_no_desc} images missing content descriptions**")
    if no_label_clickables:
        lines.append(f"- \u26a0\ufe0f **{no_label_clickables} clickable elements have no label** (invisible to screen readers)")

    a11y = summary.get("accessibilityGaps", {})
    naf_errors = a11y.get("errors", [])
    if naf_errors:
        lines.append(f"- \u274c **{len(naf_errors)} elements marked NAF** (Not Accessible for Focus) \u2014 excluded from screen readers:")
        for g in naf_errors[:5]:
            ghost = " [ghost Button]" if g.get("ghostButton") else ""
            lines.append(f"  - `{g['class']}` {g['bounds']} {g['width']}\u00d7{g['height']}px{ghost}")
            for issue in g.get("issues", []):
                lines.append(f"    {issue}")

    if not with_desc and not images_no_desc and not no_label_clickables and not naf_errors:
        lines.append("- \u2705 Basic accessibility checks passed")
    lines.append("")

    uniform = summary.get("uniformGroups", [])
    if uniform:
        lines.append("## \U0001f4d0 Uniform Layout Groups\n")
        for g in uniform[:5]:
            lines.append(f"- **{g['count']}\u00d7** {g['orientation']} group: {g['dimensions']} each, {g.get('gapPx', '?')}px gaps")
            if g.get("allClickable") and g.get("noLabels"):
                lines.append(f"  \u26a0\ufe0f All clickable, ALL unlabeled \u2014 {g['hint']}")
            elif g.get("labels"):
                lines.append(f"  Labels: {', '.join(g['labels'][:5])}")
            else:
                lines.append(f"  {g['hint']}")
        lines.append("")

    lines.append("## \U0001f50d Focus & Interaction State\n")
    focused_els = []
    disabled_clickables = 0

    def _focus_walk(el: ET.Element):
        nonlocal disabled_clickables
        if el.get("focused", "") == "true":
            cls = el.get("class", "").split(".")[-1] if el.get("class") else "View"
            txt = el.get("text", "") or el.get("content-desc", "")
            focused_els.append((cls, txt, el.get("bounds", "")))
        if el.get("clickable", "") == "true" and el.get("enabled", "") == "false":
            disabled_clickables += 1
        for child in el:
            _focus_walk(child)

    _focus_walk(root)

    if focused_els:
        for cls, txt, bounds in focused_els:
            lines.append(f"- **Focused:** `{cls}` \"{txt[:50]}\" {bounds}")
    else:
        lines.append("- No element has focus")
    if disabled_clickables:
        lines.append(f"- **Disabled buttons/inputs:** {disabled_clickables}")
    lines.append("")

    lines.append("## \u2702\ufe0f Cropping & Clip Detection\n")
    cropping = summary.get("cropping", {})
    if not cropping.get("detected"):
        lines.append("- \u2705 No cropping detected \u2014 all content fits within viewport")
    else:
        for f in cropping.get("findings", []):
            ctype = f["cropType"]
            icon = {"error": "\u274c", "warn": "\u26a0\ufe0f", "info": "\u2139\ufe0f"}.get(f["severity"], "\u2022")
            lines.append(f"{icon} **[{ctype.upper()}]** {f['detail']}")
            lines.append(f"  Container: `{f['container']}` {f['bounds']} | scroll: {f['hasScrollMechanism']}")
            for edge, key in [("\u25b2", "hiddenAbove"), ("\u25bc", "hiddenBelow"),
                              ("\u25c4", "hiddenLeft"), ("\u25ba", "hiddenRight")]:
                hidden = f.get(key, [])
                if hidden:
                    lines.append(f"  {edge} hidden: {', '.join(hidden[:3])}")
            lines.append("")
    lines.append("")

    spacing = summary.get("spacingIssues", [])
    if spacing:
        lines.append("## \U0001f4cf Spacing & Padding\n")
        for s in spacing[:8]:
            gaps = s.get("gaps", {})
            asym = ""
            if not s.get("symmetric", {}).get("vertical", True):
                asym = " \u26a0\ufe0f ASYMMETRIC"
            tight = " \u26a0\ufe0f TIGHT" if s.get("tightBottom") else ""
            lines.append(
                f"- `{s['class']}` {s['bounds']} \u2014 "
                f"top:{gaps.get('top',{}).get('dp','?')}dp "
                f"bottom:{gaps.get('bottom',{}).get('dp','?')}dp "
                f"left:{gaps.get('left',{}).get('dp','?')}dp "
                f"right:{gaps.get('right',{}).get('dp','?')}dp"
                f"{asym}{tight}"
            )
        lines.append("")
    lines.append("")

    return "\n".join(lines)


def analyze_spacing(root: ET.Element, dpi: int = 420) -> list[dict]:
    density = dpi / 160.0
    results: list[dict] = []

    def _walk(el: ET.Element):
        pb = el.get("bounds", "")
        if not pb:
            for child in el:
                _walk(child)
            return
        pm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", pb)
        if not pm:
            for child in el:
                _walk(child)
            return

        px1, py1, px2, py2 = int(pm[1]), int(pm[2]), int(pm[3]), int(pm[4])
        ph, pw = py2 - py1, px2 - px1
        if ph <= 0 or pw <= 0:
            for child in el:
                _walk(child)
            return

        children = [
            c for c in el if c.tag == "node"
            and c.get("bounds", "") not in ("", "[54,128][54,128]")
        ]
        if len(children) < 1:
            for child in children:
                _walk(child)
            return

        child_data = []
        for c in children:
            cm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", c.get("bounds", ""))
            if cm:
                child_data.append((c, int(cm[1]), int(cm[2]), int(cm[3]), int(cm[4])))
        if not child_data:
            for child in children:
                _walk(child)
            return

        child_data.sort(key=lambda x: (x[2], x[1]))

        first = child_data[0]
        last = child_data[-1]

        top_gap = first[2] - py1
        left_gap = min(c[1] for c in child_data) - px1
        bottom_gap = py2 - max(c[4] for c in child_data)
        right_gap = px2 - max(c[3] for c in child_data)

        pcls = (el.get("class") or "").split(".")[-1] or "View"
        result = {
            "class": pcls,
            "bounds": pb,
            "childCount": len(child_data),
            "gaps": {
                "top": {"px": top_gap, "dp": round(top_gap / density, 1)},
                "bottom": {"px": bottom_gap, "dp": round(bottom_gap / density, 1)},
                "left": {"px": left_gap, "dp": round(left_gap / density, 1)},
                "right": {"px": right_gap, "dp": round(right_gap / density, 1)},
            },
            "symmetric": {
                "vertical": abs(top_gap - bottom_gap) < 5,
                "horizontal": abs(left_gap - right_gap) < 5,
                "all": (abs(top_gap - bottom_gap) < 5 and abs(left_gap - right_gap) < 5),
            },
            "tightBottom": bottom_gap < 24 * density if density > 0 else False,
        }

        if len(child_data) >= 2:
            gaps_v = []
            for i in range(len(child_data) - 1):
                gap = child_data[i + 1][2] - child_data[i][4]
                gaps_v.append(gap)
            if gaps_v:
                result["childSpacing"] = {
                    "vertical": {"min": min(gaps_v), "max": max(gaps_v), "avg": sum(gaps_v) // len(gaps_v)},
                    "uniform": max(gaps_v) - min(gaps_v) < 5,
                }

        results.append(result)

        for child in children:
            _walk(child)

    _walk(root)
    return results


def analyze_cropping(root: ET.Element) -> list[dict]:
    findings: list[dict] = []
    viewport = get_viewport()
    vp_bottom = viewport.get("y", 0) + viewport.get("h", 0)
    vp_top = viewport.get("y", 0)

    overflows = analyze_tree_overflow(root)

    for ov in overflows:
        bounds = ov.get("bounds", "")
        has_scroll = ov.get("hasScrollMechanism", False)
        total_overflow = sum(ov.get("overflow", {}).values())
        hidden = (ov.get("hiddenAbove", []) + ov.get("hiddenBelow", []) +
                  ov.get("hiddenLeft", []) + ov.get("hiddenRight", []))

        content_extent = ov.get("contentExtent", {})
        hard_clip = False
        clip_detail = ""
        if content_extent.get("bottom", 0) > vp_bottom:
            hard_clip = True
            clip_detail += f"bottom ({content_extent['bottom'] - vp_bottom}px past viewport) "
        if content_extent.get("top", vp_top) < vp_top:
            hard_clip = True
            clip_detail += f"top ({vp_top - content_extent['top']}px past viewport) "

        crop_type = None
        severity = None
        detail = ""

        if hard_clip:
            crop_type = "hard"
            severity = "error"
            detail = f"Content physically off-screen: {clip_detail.strip()}"
        elif total_overflow >= 5 and not has_scroll:
            crop_type = "soft"
            severity = "warn"
            hidden_str = ", ".join(hidden[:4]) if hidden else "content outside container"
            detail = f"Overflows by {total_overflow}px with NO scroll mechanism. Hidden: {hidden_str}"
        elif total_overflow >= 5 and has_scroll:
            crop_type = "scrollable"
            severity = "info"
            edges = ", ".join(f"{e}={v}px" for e, v in ov.get("overflow", {}).items() if v > 0)
            detail = f"Overflows ({edges}) but IS scrollable."

        if crop_type:
            findings.append({
                "container": ov.get("class", "View"),
                "bounds": bounds,
                "overflowPx": total_overflow,
                "overflow": ov.get("overflow", {}),
                "cropType": crop_type,
                "severity": severity,
                "hasScrollMechanism": has_scroll,
                "detail": detail,
                "hiddenAbove": ov.get("hiddenAbove", []),
                "hiddenBelow": ov.get("hiddenBelow", []),
                "hiddenLeft": ov.get("hiddenLeft", []),
                "hiddenRight": ov.get("hiddenRight", []),
            })

    first_node = root[0] if len(root) > 0 and root.tag == "hierarchy" else root
    root_b = first_node.get("bounds", "")
    if root_b:
        rm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", root_b)
        if rm:
            root_bottom = int(rm[4])
            if root_bottom > vp_bottom:
                findings.append({
                    "container": first_node.get("class", "").split(".")[-1] or "root",
                    "bounds": root_b,
                    "overflowPx": root_bottom - vp_bottom,
                    "overflow": {"bottom": root_bottom - vp_bottom},
                    "cropType": "hard",
                    "severity": "error",
                    "hasScrollMechanism": False,
                    "detail": f"Root view extends {root_bottom - vp_bottom}px past viewport. Clipped by nav bar/window edge.",
                })

    severity_order = {"error": 0, "warn": 1, "info": 2}
    findings.sort(key=lambda f: (severity_order.get(f["severity"], 3), -f["overflowPx"]))
    return findings


def analyze_accessibility_gaps(root: ET.Element) -> list[dict]:
    gaps: list[dict] = []

    for el in root.iter():
        if el.tag != "node":
            continue
        clickable = el.get("clickable", "") == "true"
        naf = el.get("NAF", "") == "true"
        has_text = bool((el.get("text", "") or el.get("content-desc", "")).strip())

        child_texts = []
        for c in el:
            if c.tag != "node":
                continue
            t = (c.get("text", "") or c.get("content-desc", "")).strip()
            if t:
                child_texts.append(t)

        if not clickable:
            continue

        issues = []
        if naf:
            issues.append("NAF \u2014 excluded from accessibility focus")
        if not has_text and not child_texts:
            issues.append("no label \u2014 invisible to screen readers")

        if issues:
            bounds = el.get("bounds", "")
            cls = (el.get("class", "") or "").split(".")[-1] or "View"
            bm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
            w = h = 0
            if bm:
                w = int(bm[3]) - int(bm[1])
                h = int(bm[4]) - int(bm[2])

            ghost = False
            for c in el:
                if c.tag == "node" and "Button" in (c.get("class", "") or ""):
                    if c.get("bounds") == bounds:
                        ghost = True
                        break

            gaps.append({
                "class": cls,
                "bounds": bounds,
                "width": w,
                "height": h,
                "issues": issues,
                "naf": naf,
                "hasLabel": has_text or bool(child_texts),
                "childLabels": child_texts[:3],
                "ghostButton": ghost,
                "index": int(el.get("index", "0") or "0"),
                "severity": "error" if (naf and not has_text) else "warn",
            })

    gaps.sort(key=lambda g: (0 if g["severity"] == "error" else 1, -g["width"] * g["height"]))
    return gaps


def analyze_sibling_uniformity(root: ET.Element) -> list[dict]:
    results: list[dict] = []

    for parent in root.iter():
        if parent.tag != "node":
            continue
        children = [c for c in parent if c.tag == "node"]
        if len(children) < 3:
            continue

        sib_data = []
        for c in children:
            cb = c.get("bounds", "")
            cm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", cb)
            if not cm:
                continue
            cx1, cy1, cx2, cy2 = int(cm[1]), int(cm[2]), int(cm[3]), int(cm[4])
            cw, ch = cx2 - cx1, cy2 - cy1
            if cw <= 0 or ch <= 0:
                continue
            ct = (c.get("text", "") or c.get("content-desc", "")).strip()
            ccl = (c.get("class", "") or "").split(".")[-1] or "View"
            cclk = c.get("clickable", "") == "true"
            sib_data.append((cx1, cy1, cx2, cy2, cw, ch, ct, ccl, cclk))

        if len(sib_data) < 3:
            continue

        i = 0
        while i < len(sib_data) - 2:
            y_ref = sib_data[i][1]
            h_ref = sib_data[i][5]
            w_ref = sib_data[i][4]
            group = [sib_data[i]]
            j = i + 1
            while j < len(sib_data):
                sy = sib_data[j][1]
                sh = sib_data[j][5]
                sw = sib_data[j][4]
                if abs(sy - y_ref) < 5 and abs(sh - h_ref) < 5 and abs(sw - w_ref) < 3:
                    group.append(sib_data[j])
                    j += 1
                else:
                    break
            if len(group) >= 3:
                x_range = max(s[0] for s in group) - min(s[0] for s in group)
                y_range = max(s[1] for s in group) - min(s[1] for s in group)
                if x_range > y_range:
                    orientation = "horizontal"
                    sorted_group = sorted(group, key=lambda s: s[0])
                    gaps_list = [sorted_group[k + 1][0] - sorted_group[k][2] for k in range(len(sorted_group) - 1)]
                else:
                    orientation = "vertical"
                    sorted_group = sorted(group, key=lambda s: s[1])
                    gaps_list = [sorted_group[k + 1][1] - sorted_group[k][3] for k in range(len(sorted_group) - 1)]

                uniform_gaps = max(gaps_list) - min(gaps_list) < 5 if gaps_list else False
                all_clickable = all(s[8] for s in group)
                no_labels = all(not s[6] for s in group)
                gap_px = gaps_list[0] if uniform_gaps else None

                results.append({
                    "count": len(group),
                    "orientation": orientation,
                    "bounds": [f"[{s[0]},{s[1]}][{s[2]},{s[3]}]" for s in sorted_group],
                    "dimensions": f"{sorted_group[0][4]}\u00d7{sorted_group[0][5]}px",
                    "gapPx": gap_px,
                    "uniformGaps": uniform_gaps,
                    "equalSize": True,
                    "allClickable": all_clickable,
                    "noLabels": no_labels,
                    "labels": [s[6][:30] for s in sorted_group if s[6]],
                    "hint": ("Uniform clickable row, NO labels \u2014 likely toolbar/chip group"
                             if (all_clickable and no_labels) else
                             "Uniform clickable row with labels"
                             if all_clickable else
                             "Uniform layout row"),
                })
                i = j
            else:
                i += 1

    return results


def _container_children_sig(root: ET.Element, bounds: str | None) -> tuple:
    """Fingerprint of a container's direct children for movement detection.

    Sorted set of (class, text, content-desc, x1, y1, x2, y2). Positions are
    included, so the signature changes when content scrolls and is stable when
    the list is at its end (bounces back to identical positions). Used to make
    canScrollMore honest: content that moved = more content in that direction.
    """
    if not bounds:
        return ()
    try:
        for el in root.iter():
            if el.tag != "node":
                continue
            if el.get("bounds", "") == bounds:
                sig = []
                for child in el:
                    if child.tag != "node":
                        continue
                    bm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                                  child.get("bounds", "") or "")
                    if not bm:
                        continue
                    sig.append((child.get("class", "").split(".")[-1] or "View",
                                child.get("text", ""),
                                child.get("content-desc", ""),
                                int(bm[1]), int(bm[2]), int(bm[3]), int(bm[4])))
                return tuple(sorted(sig))
    except Exception:
        pass
    return ()


def perform_scroll(
    direction: str,
    container_bounds: str | None = None,
    percentage: float = 0.85,
    speed: str = "normal",
    anchor: str = "center",
    pre_xml: str | None = None,
    post_xml_out: list | None = None,
    viewport: dict | None = None,
) -> dict:
    """Swipe once and report the movement.

    Optional arguments let a caller skip device reads it already made:
    ``pre_xml`` is a tree taken before this swipe, ``viewport`` a viewport
    already read. ``post_xml_out`` (a list) receives the post-swipe tree so the
    caller can reuse it as the next pre-swipe tree.
    """

    if container_bounds:
        bm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", container_bounds)
        if not bm:
            return {"error": f"Invalid container bounds: {container_bounds}"}
        cx1, cy1, cx2, cy2 = int(bm[1]), int(bm[2]), int(bm[3]), int(bm[4])
    else:
        if viewport is None:
            viewport = get_viewport()
        cx1 = viewport.get("x", 0)
        cy1 = viewport.get("y", 0)
        cx2 = cx1 + viewport.get("w", 1080)
        cy2 = cy1 + viewport.get("h", 1920)

    cw, ch = cx2 - cx1, cy2 - cy1
    if cw <= 0 or ch <= 0:
        return {"error": "Container has zero area"}

    anchor_map = {
        "top-left": (cx1, cy1),
        "top": ((cx1 + cx2) // 2, cy1),
        "top-right": (cx2, cy1),
        "left": (cx1, (cy1 + cy2) // 2),
        "center": ((cx1 + cx2) // 2, (cy1 + cy2) // 2),
        "right": (cx2, (cy1 + cy2) // 2),
        "bottom-left": (cx1, cy2),
        "bottom": ((cx1 + cx2) // 2, cy2),
        "bottom-right": (cx2, cy2),
    }
    ax, ay = anchor_map.get(anchor, anchor_map["center"])

    speed_map = {"slow": 800, "normal": 300, "fast": 100}
    duration_ms = speed_map.get(speed, 300)

    direction_map = {
        "down": (0, -1),
        "up": (0, +1),
        "right": (-1, 0),
        "left": (+1, 0),
    }
    if direction not in direction_map:
        return {"error": f"Unknown direction: {direction}. Use up/down/left/right."}
    dx, dy = direction_map[direction]

    if direction in ("up", "down"):
        distance = int(ch * percentage)
    else:
        distance = int(cw * percentage)

    tx = max(0, ax + dx * distance)
    ty = max(0, ay + dy * distance)
    # The viewport/container is on screen, so a swipe inside it needs no clamp.
    # One that reaches its far edge is clamped to the real screen (rotation and
    # `wm size` included), read only then.
    if max(ax, tx) >= cx2 or max(ay, ty) >= cy2:
        display = get_display()
        max_x = (display["w"] if display else cx2) - 1
        max_y = (display["h"] if display else cy2) - 1
        ax, tx = min(ax, max_x), min(tx, max_x)
        ay, ty = min(ay, max_y), min(ty, max_y)

    if tx == ax and ty == ay:
        return {"error": "Scroll distance too small \u2014 swipe would be zero pixels"}

    # Capture the container's children BEFORE the swipe so we can tell whether
    # the swipe actually moved content (honest canScrollMore). The heuristic
    # below can false-negative when a large swipe lands with the fold exactly
    # at the container edge while more content still exists below.
    try:
        if pre_xml is None:
            pre_xml = get_view_xml()
        pre_root = ET.fromstring(pre_xml)
        pre_sig = _container_children_sig(pre_root, container_bounds)
    except Exception:
        pre_sig = ()

    try:
        get_device().shell(
            f"input swipe {ax} {ay} {tx} {ty} {duration_ms}",
            timeout=config.SHELL_TIMEOUT_NORMAL,
        )
        time.sleep(0.5)
    except Exception as exc:
        return {"error": f"Scroll swipe failed: {exc}"}

    try:
        xml_str = get_view_xml()
        root = ET.fromstring(xml_str)
        if post_xml_out is not None:
            post_xml_out.append(xml_str)
    except Exception:
        return {
            "scrolled": True,
            "direction": direction,
            "distancePx": max(abs(tx - ax), abs(ty - ay)),
            "from": (ax, ay),
            "to": (tx, ty),
            "container": container_bounds or "viewport",
            "durationMs": duration_ms,
            "note": "Scroll executed but post-scroll tree analysis failed.",
        }

    can_scroll_more = {"up": False, "down": False, "left": False, "right": False}
    overflow_info = {}

    # Honest movement check: if the container's children changed positions,
    # the swipe moved content -> there is (or was) more in that direction.
    # This corrects the overflow heuristic's false-negative.
    post_sig = _container_children_sig(root, container_bounds)
    content_moved = bool(pre_sig) and pre_sig != post_sig

    target_bounds = container_bounds
    for el in root.iter():
        if el.get("bounds") == target_bounds:
            children = [c for c in el if c.tag == "node"]
            if children:
                min_top = min(int(re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                    c.get("bounds", "")).group(2)) for c in children if c.get("bounds"))
                max_bottom = max(int(re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                    c.get("bounds", "")).group(4)) for c in children if c.get("bounds"))
                min_left = min(int(re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                    c.get("bounds", "")).group(1)) for c in children if c.get("bounds"))
                max_right = max(int(re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                    c.get("bounds", "")).group(3)) for c in children if c.get("bounds"))

                if max_bottom - cy2 > 5:
                    can_scroll_more["down"] = True
                if cy1 - min_top > 5:
                    can_scroll_more["up"] = True
                if max_right - cx2 > 5:
                    can_scroll_more["right"] = True
                if cx1 - min_left > 5:
                    can_scroll_more["left"] = True

                overflow_info = {
                    "overflowAbove": max(cy1 - min_top, 0),
                    "overflowBelow": max(max_bottom - cy2, 0),
                    "overflowLeft": max(cx1 - min_left, 0),
                    "overflowRight": max(max_right - cx2, 0),
                }
            break

    # Correct the heuristic: a swipe that visibly moved content means there is
    # (or just was) more in that direction — the fold-at-edge false-negative
    # can't hide that.
    if content_moved:
        can_scroll_more[direction] = True

    needs_more = any(can_scroll_more.values())
    dir_opposite = {"up": "down", "down": "up", "left": "right", "right": "left"}
    hint_parts = []
    if can_scroll_more.get(direction):
        hint_parts.append(f"more content in scroll direction ({direction})")
    opposite = dir_opposite.get(direction, "")
    if can_scroll_more.get(opposite):
        hint_parts.append(f"content also available in opposite direction ({opposite})")

    return {
        "scrolled": True,
        "direction": direction,
        "distancePx": max(abs(tx - ax), abs(ty - ay)),
        "from": (ax, ay),
        "to": (tx, ty),
        "container": container_bounds or "viewport",
        "durationMs": duration_ms,
        "canScrollMore": can_scroll_more,
        "contentMoved": content_moved,
        "overflow": overflow_info,
        "needsMoreScroll": needs_more,
        "hint": ". ".join(hint_parts) if hint_parts else "No more scrollable content in any direction.",
    }


def find_primary_scroll_container(root: ET.Element, direction: str = "down") -> ET.Element | None:
    """Find the primary scrollable container in an XML view tree.

    Direction-aware: for up/down pick the tallest scrollable, for left/right
    the widest. Class name breaks the tie — a HorizontalScrollView is a better
    left/right target than a full-width vertical ScrollView even if the latter
    is wider. Falls back to size alone when no class matches the axis.
    """
    horizontal = direction in ("left", "right")
    vertical_cls = {"scrollview", "listview", "recyclerview", "nestedscrollview", "gridview"}
    horizontal_cls = {"horizontalscrollview", "viewpager", "recyclerview", "gridview"}
    wanted = horizontal_cls if horizontal else vertical_cls

    candidates = []
    for el in root.iter():
        if el.tag != "node":
            continue
        scr = el.get("scrollable", "") == "true"
        cls = (el.get("class", "") or "").split(".")[-1]
        is_scroll_cls = cls.lower() in config.SCROLLABLE_CLASSES
        if not (scr or is_scroll_cls):
            continue
        b = el.get("bounds", "")
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", b)
        if not m:
            continue
        w = int(m[3]) - int(m[1])
        h = int(m[4]) - int(m[2])
        if (horizontal and w <= 20) or (not horizontal and h <= 20):
            continue
        candidates.append(el)

    def _axis(e):
        b = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", e.get("bounds", "") or "")
        w = int(b.group(3)) - int(b.group(1))
        h = int(b.group(4)) - int(b.group(2))
        return w if horizontal else h

    # Prefer candidates whose class matches the scroll axis; use size to break
    # ties within the same class group.
    class_match = [c for c in candidates
                   if (c.get("class", "") or "").split(".")[-1].lower() in wanted]
    pool = class_match if class_match else candidates
    if not pool:
        return None
    return max(pool, key=_axis)


def full_screen_tree(
    max_scrolls: int = 15,
    direction: str = "down",
    percentage: float = 0.6,
) -> dict:
    """Scroll through scrollable content and build a merged view tree with all elements.

    Captures the view tree at each scroll position, finds the primary scrollable
    container, extracts its direct children, deduplicates them across scroll
    positions, and returns a single unified tree with sensible hierarchical IDs.
    Elements at the same X-position with the same structure are considered
    identical (handles vertical scrolling where Y changes but X does not).
    """
    import copy as _copy

    from .view_tree import (
        get_view_xml, xml_to_markdown, collapse_xml, build_ui_tree,
        _ui_node_to_md, _is_full_screen,
    )

    def _element_key(el: ET.Element) -> str:
        cls = (el.get("class", "") or "").split(".")[-1] or "View"
        text = el.get("text", "") or ""
        cd = el.get("content-desc", "") or ""
        rid = el.get("resource-id", "") or ""
        clk = el.get("clickable", "") or ""
        bounds = el.get("bounds", "") or ""
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds)
        x_key = f"{m[1]}|{m[3]}" if m else "0|0"
        base = f"{cls}|{text}|{cd}|{rid}|{clk}|{x_key}"
        for child in el:
            if child.tag == "node":
                base += "|" + _element_key(child)
        return base

    def _collect_children(root: ET.Element, sc_bounds: str,
                          seen: set[str], out: list) -> bool:
        for el in root.iter():
            if el.tag == "node" and el.get("bounds", "") == sc_bounds:
                for child in el:
                    if child.tag == "node":
                        fp = _element_key(child)
                        if fp not in seen:
                            seen.add(fp)
                            out.append(_copy.deepcopy(child))
                return True
        return False

    def _tag_virtual(children: list[ET.Element]) -> None:
        """Tag elements not part of the initial viewport.

        After full_screen_tree scrolls, the device is left at the LAST scroll
        position, but each collected element keeps the bounds from whichever
        scroll step captured it. Elements collected during scrolls therefore
        hold coordinates that do NOT match the current screen — tapping them
        can hit a different widget. Mark them `virtual` so callers know these
        coordinates are for discovery only, not for tap targeting.
        """
        for el in children:
            el.set("virtual", "true")

    def _anchor_fp(el: ET.Element) -> str:
        """Stable identity for an item in a vertical list: same X-column + text."""
        cls = (el.get("class", "") or "").split(".")[-1] or "View"
        text = el.get("text", "") or ""
        cd = el.get("content-desc", "") or ""
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", el.get("bounds", "") or "")
        x_key = f"{m[1]}|{m[3]}" if m else "0|0"
        return f"{cls}|{text}|{cd}|{x_key}"

    def _sc_container(root: ET.Element, sc_bounds: str) -> ET.Element | None:
        for el in root.iter():
            if el.tag == "node" and el.get("bounds", "") == sc_bounds:
                return el
        return None

    def _topmost_visible(root: ET.Element, sc_bounds: str) -> tuple | None:
        """Return (fingerprint, y1) of the topmost visible child, or None."""
        sc = _sc_container(root, sc_bounds)
        if sc is None:
            return None
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", sc_bounds)
        sc_top = int(m[2]) if m else 0
        best = None
        for child in sc:
            if child.tag != "node":
                continue
            cm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", child.get("bounds", "") or "")
            if not cm:
                continue
            y1, y2 = int(cm[2]), int(cm[4])
            if y2 <= sc_top + 2:  # fully clipped above the viewport
                continue
            fp = _anchor_fp(child)
            if best is None or y1 < best[1]:
                best = (fp, y1)
        return best

    def _find_anchor_y(root: ET.Element, sc_bounds: str, fp: str) -> int | None:
        """Y position of the anchor element in a given tree, or None if absent."""
        sc = _sc_container(root, sc_bounds)
        if sc is None:
            return None
        for child in sc:
            if child.tag == "node" and _anchor_fp(child) == fp:
                cm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", child.get("bounds", "") or "")
                if cm:
                    return int(cm[2])
        return None

    def _restore_anchor(anchor_fp: str, anchor_y: int, opp: str) -> None:
        """Scroll back until the anchor item sits at its original Y.

        Count-based rewind is unreliable (the final scroll hits the wall and
        moves less than a full step), so after a coarse rewind we verify
        against the anchor and correct in small steps, overshoot included.
        """
        for _ in range(max_scrolls + 2):
            try:
                cur_xml = get_view_xml()
                cur_root = ET.fromstring(cur_xml)
            except Exception:
                return
            cur_y = _find_anchor_y(cur_root, scroll_bounds, anchor_fp)
            if cur_y is None:
                # Anchor scrolled out of view: assume it is above (start > now).
                direction = opp
            elif abs(cur_y - anchor_y) <= 10:
                return  # restored
            else:
                direction = opp if cur_y > anchor_y else ("down" if opp == "up" else "up")
            restore = perform_scroll(
                direction=direction, percentage=0.35,
                speed="normal", anchor="center",
            )
            if "error" in restore:
                return
            time.sleep(0.3)

    # Step 1: Initial capture
    initial_xml = get_view_xml()
    initial_root = ET.fromstring(initial_xml)

    sc_element = find_primary_scroll_container(initial_root, direction)
    if sc_element is None:
        md = xml_to_markdown(initial_xml)
        return {
            "tree": md,
            "scrollsPerformed": 0,
            "totalElementsDiscovered": 0,
            "reachedEnd": True,
            "note": "No scrollable container found on screen",
        }

    scroll_bounds = sc_element.get("bounds", "")
    seen = set()
    unique_children: list[ET.Element] = []

    # Collect from initial position (these coordinates match the screen BEFORE
    # full_screen_tree starts scrolling — they are re-validated after the
    # restore pass at Step 2b).
    collapsed_initial = collapse_xml(initial_root)
    _collect_children(collapsed_initial, scroll_bounds, seen, unique_children)

    # The item at the top of the initial viewport is our restore anchor.
    anchor = _topmost_visible(initial_root, scroll_bounds)
    anchor_fp = anchor[0] if anchor else ""
    anchor_y = anchor[1] if anchor else 0

    # Step 2: Scroll and collect more
    scrolled = 0
    for step in range(max_scrolls):
        sr = perform_scroll(
            direction=direction, percentage=percentage,
            speed="normal", anchor="center",
        )
        if "error" in sr:
            break
        time.sleep(0.3)
        scrolled += 1

        try:
            new_xml = get_view_xml()
            new_root = ET.fromstring(new_xml)
        except Exception:
            break

        collapsed_new = collapse_xml(new_root)

        # Every element first discovered during a scroll is virtual: the
        # device is left at a later scroll position, so its captured bounds
        # do not match what is currently on screen.
        before = len(unique_children)
        found = _collect_children(collapsed_new, scroll_bounds, seen, unique_children)
        if found:
            for el in unique_children[before:]:
                el.set("virtual", "true")
        if not found:
            break
        # End-of-list for a discovery loop = no NEW unique children appeared,
        # not canScrollMore: that heuristic false-negatives when a large swipe
        # lands with the fold exactly at the container edge while more content
        # (already-seen items would move, but unseen ones below are still not
        # composed). If this step added nothing new, we've seen everything.
        if len(unique_children) == before:
            break

    # Step 2b: Restore the scroll position we started from.
    # full_screen_tree leaves the device at the LAST scroll step; scroll back
    # until the anchor item from the initial capture returns to its original
    # Y — verified, not counted, so it tolerates wall-bounces on the way down.
    opposite = {"down": "up", "up": "down", "left": "right", "right": "left"}
    if scrolled and direction in opposite and anchor_fp:
        _restore_anchor(anchor_fp, anchor_y, opposite[direction])

    # Step 3: Build merged tree
    merged_root = _copy.deepcopy(collapsed_initial)

    def _replace_sc_children(el):
        if el.tag == "node" and el.get("bounds", "") == scroll_bounds:
            for child in list(el):
                if child.tag == "node":
                    el.remove(child)
            for child in unique_children:
                el.append(_copy.deepcopy(child))
            return True
        for child in el:
            if child.tag == "node":
                if _replace_sc_children(child):
                    return True
        return False

    _replace_sc_children(merged_root)

    # Build UiNode tree and render
    merged_tree = build_ui_tree(merged_root)
    lines = ["## Full Screen View Tree", ""]
    lines.append(
        "> Nodes marked (virtual) were collected from other scroll positions — "
        "their bounds are a MAP, not the current screen. Do NOT tap virtual "
        "coordinates; scroll until the item is visible, then re-query the tree "
        "or use scroll_to_text(tap=true)."
    )
    lines.append("")
    if merged_tree.type == "Container" and merged_tree.bounds and _is_full_screen(merged_tree.bounds):
        for child in merged_tree.children:
            _ui_node_to_md(child, 0, lines)
    else:
        _ui_node_to_md(merged_tree, 0, lines)
    md = "\n".join(lines)

    return {
        "tree": md,
        "scrollsPerformed": scrolled,
        "totalElementsDiscovered": len(unique_children),
        "virtualElements": sum(
            1 for el in unique_children if el.get("virtual") == "true"
        ),
        "note": (
            f"Scrolled {scrolled} time(s), found {len(unique_children)} unique elements "
            f"across all scroll positions. Scroll position restored."
        ),
    }


def _node_label(node) -> str:
    """Resolve a UiNode's label for overlap reporting."""
    if node.text:
        return node.text
    if node.content_desc:
        return node.content_desc
    for c in node.children:
        if c.text:
            return c.text
        if c.content_desc:
            return c.content_desc
    return ""


def _naf_anchor(e: dict, elements: list[dict]) -> str:
    """Describe an unlabeled (NAF) clickable relative to its nearest labeled neighbor.

    Returns a compact string like `unlabeled@130,2057 (left of "Pay it now")`
    so the AI can tap it AND infer what it is without a second lookup.
    """
    cx = (e["x1"] + e["x2"]) // 2
    cy = (e["y1"] + e["y2"]) // 2
    base = f"unlabeled@{cx},{cy}"

    # Nearest labeled element (text or content-desc), excluding other NAF nodes.
    nearest = None
    best_dist = None
    for other in elements:
        label = other.get("txt") or other.get("desc")
        if not label or other.get("naf"):
            continue
        ox = (other["x1"] + other["x2"]) // 2
        oy = (other["y1"] + other["y2"]) // 2
        dist = (ox - cx) ** 2 + (oy - cy) ** 2
        if best_dist is None or dist < best_dist:
            best_dist = dist
            nearest = other
    if nearest is None:
        return base

    ox = (nearest["x1"] + nearest["x2"]) // 2
    oy = (nearest["y1"] + nearest["y2"]) // 2
    # Direction words, using a gap-aware threshold: horizontal vs vertical bias.
    dx = ox - cx
    dy = oy - cy
    if abs(dx) > abs(dy) * 1.5:
        rel = "left of" if dx < 0 else "right of"
    elif abs(dy) > abs(dx) * 1.5:
        rel = "above" if dy < 0 else "below"
    else:
        rel = "near"
    label = (nearest["txt"] or nearest["desc"]).strip()
    return f'{base} ({rel} "{label}")'


def _format_overlays(xml_str: str, window_z: int | None = None) -> str | None:
    """Return a compact 'Overlays:' line for the screen description.

    Builds the collapsed UiNode tree (which carries z_index + overlap flags)
    and reports only overlaps between DISTINCT labeled elements — skipping
    benign pairs like a button and its own text label (same label).
    """
    from .view_tree import (
        ET, build_ui_tree, attach_window_z, collapse_xml,
    )

    try:
        root = ET.fromstring(xml_str)
        root = collapse_xml(root)
        tree = build_ui_tree(root)
        if window_z is not None:
            attach_window_z(tree, window_z)
    except Exception:
        return None

    parts: list[str] = []
    seen: set[tuple[str, str]] = set()

    def walk(node):
        # node's children are siblings of each other; each child's overlaps
        # reference another child of the same node.
        for child in node.children:
            for ov in child.overlaps:
                other = next(
                    (c for c in node.children if c.id == ov["with"]), None
                )
                if other is None:
                    continue
                label_a = _node_label(child)
                label_b = _node_label(other)
                if not label_a or not label_b or label_a == label_b:
                    continue
                key = tuple(sorted((f"{child.id}:{label_a}", f"{other.id}:{label_b}")))
                if key in seen:
                    continue
                seen.add(key)
                above, below = (child, other) if ov["above"] else (other, child)
                parts.append(f'"{_node_label(above)}" above "{_node_label(below)}"')
        for c in node.children:
            walk(c)

    walk(tree)
    if not parts:
        return None
    return "**Overlays:** " + "; ".join(parts[:5])


def describe_screen(xml_str: str | None = None, dialogs: list | None = None) -> str:
    """Generate a human-readable description of the current screen.

    Extracts the app bar title, tab/segment/filter indicators, summary stats,
    prominent labels (incl. empty states), bottom navigation, key clickable
    actions, list patterns, and dialog state. Much more informative than
    get_current_activity() for Compose apps where everything lives in a single
    activity.

    Returns a markdown-formatted string.
    """
    if xml_str is None:
        from .view_tree import get_view_xml
        xml_str = get_view_xml()

    try:
        root = ET.fromstring(xml_str)
    except Exception:
        return "_(unable to parse view tree)_"

    # Collect all labeled elements
    elements = []
    for el in root.iter():
        if el.tag != "node":
            continue
        bounds_str = el.get("bounds", "")
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds_str)
        if not m:
            continue
        x1, y1, x2, y2 = int(m[1]), int(m[2]), int(m[3]), int(m[4])
        cls = (el.get("class", "") or "").split(".")[-1] or "View"
        txt = (el.get("text", "") or "").strip()
        desc = (el.get("content-desc", "") or "").strip()
        rid = (el.get("resource-id", "") or "").split("/")[-1]
        clickable = el.get("clickable", "") == "true"
        checkable = el.get("checkable", "") == "true"
        enabled = el.get("enabled", "") != "false"
        focused = el.get("focused", "") == "true"
        checked = el.get("checked", "") == "true"
        selected = el.get("selected", "") == "true"
        naf = el.get("NAF", "") == "true"

        elements.append({
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "w": x2 - x1, "h": y2 - y1,
            "cls": cls, "txt": txt, "desc": desc, "rid": rid,
            "clickable": clickable, "checkable": checkable, "enabled": enabled,
            "focused": focused, "checked": checked, "selected": selected,
            "naf": naf,
        })

    if not elements:
        return "_(empty view tree)_"

    # Screen dimensions from the real viewport (NOT content extent — a
    # scrolling screen or an off-viewport node would inflate max(y2)/max(x2)
    # and corrupt every section band below).
    try:
        from .window import get_viewport
        _vp = get_viewport()
        screen_w = _vp["w"] or 1080
        screen_h = _vp["h"] or 1920
    except Exception:
        screen_w = max(e["x2"] for e in elements) or 1080
        screen_h = max(e["y2"] for e in elements) or 1920

    def _contained_text(e: dict) -> str:
        """For a clickable container, resolve its label from descendant text.

        Compose puts the visible text on a child TextView of the clickable node,
        so `clickable AND text` on one node rarely matches. Find the largest
        labeled descendant (text first, content-desc fallback — icon-only
        buttons like Close have no visible text but carry a content-desc).
        """
        inner = [t for t in elements
                 if (t["txt"] or t["desc"])
                 and t["x1"] >= e["x1"] and t["x2"] <= e["x2"]
                 and t["y1"] >= e["y1"] and t["y2"] <= e["y2"]]
        if not inner:
            return ""
        inner.sort(key=lambda t: (t["x2"] - t["x1"]) * (t["y2"] - t["y1"]), reverse=True)
        best = inner[0]
        return best["txt"] or best["desc"]

    def _row_label_left_of(e: dict) -> str:
        """Find a text label sitting to the LEFT of a control on the same row.

        Compose forms often place the field/toggle label as a sibling TextView
        to the left of the control (e.g. "Enabled" next to a switch). Returns
        the closest such label, or "" if none.
        """
        cy = (e["y1"] + e["y2"]) / 2
        candidates = [t for t in elements
                      if t["txt"]
                      and t["x2"] <= e["x1"]                # strictly to the left
                      and t["y1"] <= cy + 40 and t["y2"] >= cy - 40]  # same row
        if not candidates:
            return ""
        # Closest horizontally to the control, then best vertical overlap
        candidates.sort(key=lambda t: (e["x1"] - t["x2"],
                                       abs((t["y1"] + t["y2"]) / 2 - cy)))
        return candidates[0]["txt"]

    lines: list[str] = []

    # ── Title / App Bar ──
    # Title = text in top 15% of screen, below status bar, closest to top
    top_area = [e for e in elements if e["y2"] < screen_h * 0.15 and e["y1"] > 100
                and e["txt"] and e["w"] > 40]
    consumed: set[int] = set()  # element ids already surfaced
    if top_area:
        top_area.sort(key=lambda e: e["y1"])  # closest to top first
        title = top_area[0]
        lines.append(f"**Screen:** \"{title['txt']}\"")
        consumed.add(id(title))
    else:
        lines.append("**Screen:** _(no title found)_")

    # ── Tabs / Filter rows (top quarter) ──
    # Lower width threshold (>=24) so short labels like "All" count.
    tab_candidates = [e for e in elements
                      if e["y1"] < screen_h * 0.25
                      and e["txt"]
                      and e["w"] >= 24
                      and e["w"] < screen_w * 0.4]
    tab_rows: dict[int, list[dict]] = {}
    for e in tab_candidates:
        row_key = e["y1"] // 20  # group by row (20px tolerance)
        tab_rows.setdefault(row_key, []).append(e)

    tab_lines: list[str] = []
    filter_lines: list[str] = []
    for row_els in tab_rows.values():
        if len(row_els) < 2:
            continue
        tabs = sorted(row_els, key=lambda e: e["x1"])
        parts = []
        for t in tabs:
            marker = "**" if (t.get("checked") or t.get("selected")) else ""
            parts.append(f"{marker}{t['txt']}{marker}")
            consumed.add(id(t))
        joined = " | ".join(parts)
        if not tab_lines:
            tab_lines.append(joined)
        else:
            filter_lines.append(joined)
    if tab_lines:
        lines.append(f"**Tabs:** {tab_lines[0]}")
    for fl in filter_lines:
        lines.append(f"**Filters:** {fl}")

    # ── Prominent labels (body: between title/tabs and bottom nav) ──
    body_labels = [e for e in elements
                   if e["txt"]
                   and id(e) not in consumed
                   and e["y1"] >= screen_h * 0.15
                   and e["y2"] <= screen_h * 0.88]
    body_labels.sort(key=lambda e: e["y1"])

    # Stats: short numeric/symbol values (bill counts, totals) — surface all
    stats = [e for e in body_labels
             if e["txt"] in ("—", "-", "0") or re.fullmatch(r"[0-9.,$%€£\u2014\-\u2212]{1,10}", e["txt"])]
    if stats:
        lines.append("**Stats:** " + ", ".join(f'“{e["txt"]}”' for e in stats[:6]))

    # Content: real text labels, prioritize big/standalone text (empty states)
    content_pool = [e for e in body_labels if e not in stats]
    prominent = [e for e in content_pool
                 if e["w"] > 80 and len(e["txt"]) > 1][:8]
    if prominent:
        labels = [f'“{e["txt"]}”' for e in prominent]
        lines.append(f"**Content:** {', '.join(labels)}")

    # ── Bottom navigation (bottom 12%) ──
    nav = [e for e in elements
           if e["txt"]
           and e["y1"] > screen_h * 0.88
           and e["y1"] < screen_h
           and id(e) not in consumed]
    if nav:
        nav.sort(key=lambda e: e["x1"])
        nav_parts = []
        for n in nav:
            marker = "**" if (n.get("selected") or n.get("checked")) else ""
            nav_parts.append(f"{marker}{n['txt']}{marker}")
        lines.append("**Nav:** " + " | ".join(nav_parts))

    # ── Clickable actions (resolve label from container children for Compose) ──
    actions: list[str] = []
    naf_actions: list[str] = []
    seen: set[str] = set()
    for e in sorted(elements, key=lambda e: e["y1"]):
        if not e["clickable"] or not e["enabled"]:
            continue
        label = e["txt"] or e["desc"] or _contained_text(e)
        if label:
            if label not in seen:
                seen.add(label)
                actions.append(label)
        elif e["naf"]:
            # NAF (Not Accessibility-Friendly): unlabeled icon-only button.
            # Still interactive — surface it with its CENTER point so the AI
            # can tap(x, y) directly without a second lookup, anchored to the
            # nearest labeled neighbor so the AI can also infer its purpose.
            naf_actions.append(_naf_anchor(e, elements))
    if actions:
        lines.append(f"**Actions ({len(actions)}):** " + ", ".join(f'"{a}"' for a in actions[:8]))
    if naf_actions:
        lines.append("**Unlabeled clickables:** " + ", ".join(naf_actions[:6]))

    # ── Toggles / switches (checkable elements with their on/off state) ──
    toggles: list[str] = []
    toggle_seen: set[str] = set()
    for e in sorted(elements, key=lambda e: e["y1"]):
        if not e["checkable"] or not e["enabled"]:
            continue
        label = e["txt"] or e["desc"] or _contained_text(e)
        if not label:
            # Compose rows: the label is a sibling TextView to the LEFT of the
            # switch on the same row (not a descendant of it).
            label = _row_label_left_of(e)
        label = label or f"toggle@({e['x1']},{e['y1']})"
        key = f"{label}:{e['checked']}"
        if key in toggle_seen:
            continue
        toggle_seen.add(key)
        state = "ON" if e["checked"] else "OFF"
        toggles.append(f"{label} [{state}]")
    if toggles:
        lines.append(f"**Toggles:** " + ", ".join(toggles[:8]))

    # ── Focused element ──
    focused = [e for e in elements if e["focused"]]
    if focused:
        fe = focused[0]
        lines.append(f"**Focused:** \"{fe['txt'] or fe['desc'] or fe['rid'] or fe['cls']}\" "
                     f"at [{fe['x1']},{fe['y1']}][{fe['x2']},{fe['y2']}]")

    # ── Dialogs (exclude system/status bar overlays) ──
    if dialogs is None:
        from .window import get_window_info
        try:
            wi = get_window_info()
            all_dialogs = [w for w in wi.get("windows", []) if w.get("isDialog") and w.get("visible")]
            dialogs = [d for d in all_dialogs
                       if d.get("package", "") not in ("com.android.systemui", "com.google.android.tts")]
        except Exception:
            dialogs = []
    if dialogs:
        lines.append(f"**\U0001f4ac Dialogs ({len(dialogs)}):** " +
                     ", ".join(d.get("activity", "?").split("/")[-1] for d in dialogs[:3]))

    # ── Overlays (floating/stacked siblings with distinct labels) ──
    overlay_line = _format_overlays(xml_str)
    if overlay_line:
        lines.append(overlay_line)

    # ── Footer: element count ──
    lines.append(f"_(total elements: {len(elements)}, "
                 f"clickable: {len([e for e in elements if e['clickable']])}, "
                 f"screen: {screen_w}x{screen_h})_")

    return "\n".join(lines)


def explore_scroll(
    container_bounds: str | None = None,
    max_scrolls: int = 5,
    direction: str = "down",
    percentage: float = 0.6,
) -> dict:

    try:
        xml_str = get_view_xml()
        root = ET.fromstring(xml_str)
    except Exception as exc:
        return {"error": f"Pre-scroll tree failed: {exc}"}

    def _fingerprints(node: ET.Element) -> set[str]:
        fps = set()
        for el in node.iter():
            if el.tag != "node":
                continue
            b = el.get("bounds", "")
            t = (el.get("text", "") or el.get("content-desc", "")).strip()
            cls = (el.get("class", "") or "").split(".")[-1] or "View"
            clk = el.get("clickable", "") == "true"
            is_edit = "EditText" in (el.get("class", "") or "")
            fp = f"{cls}|{b}"
            if t:
                fp += f"|text={t[:40]}"
            if clk:
                fp += "|clickable"
            if is_edit:
                fp += "|edit"
            fps.add(fp)
        return fps

    def _labels(node: ET.Element) -> list[str]:
        return [(el.get("text", "") or el.get("content-desc", "")).strip()
                for el in node.iter() if el.tag == "node"
                and (el.get("text", "") or el.get("content-desc", "")).strip()]

    before_fps = _fingerprints(root)
    before_labels = _labels(root)
    all_fps = set(before_fps)
    all_labels = list(before_labels)

    scroll_steps = []
    consecutive_no_change = 0
    for step in range(max_scrolls):
        result = perform_scroll(
            direction=direction, container_bounds=container_bounds,
            percentage=percentage, speed="normal", anchor="center",
        )
        if "error" in result:
            scroll_steps.append({"step": step + 1, "error": result["error"]})
            break

        try:
            xml_str = get_view_xml()
            root = ET.fromstring(xml_str)
        except Exception:
            scroll_steps.append({"step": step + 1, "error": "Post-scroll dump failed"})
            break

        after_fps = _fingerprints(root)
        after_labels = _labels(root)
        new_count = len(after_fps - all_fps)
        disappeared = len(before_fps - after_fps)
        all_fps |= after_fps
        new_labs = [l for l in after_labels if l not in all_labels]
        all_labels.extend(new_labs)

        can_more = result.get("canScrollMore", {})

        scroll_steps.append({
            "step": step + 1,
            "newElements": new_count,
            "disappearedElements": disappeared,
            "newLabels": new_labs[:12],
            "totalDiscovered": len(all_fps),
            "canScrollMore": can_more,
        })
        before_fps = after_fps

        tree_changed = new_count > 0 or disappeared > 0
        if not can_more.get(direction) and not tree_changed:
            consecutive_no_change += 1
            if consecutive_no_change >= 2:
                scroll_steps.append({
                    "step": step + 1, "reachedEnd": True,
                    "note": "No overflow AND no tree change for 2 consecutive scrolls",
                })
                break
        else:
            consecutive_no_change = 0

    edit_count = sum(1 for f in all_fps if "|edit" in f)
    click_count = sum(1 for f in all_fps if "|clickable" in f)
    text_count = sum(1 for f in all_fps if "|text=" in f)
    scrolled = len([s for s in scroll_steps if "error" not in s])
    reached = bool(scroll_steps and scroll_steps[-1].get("reachedEnd"))

    return {
        "explored": True,
        "scrollsPerformed": scrolled,
        "totalElementsDiscovered": len(all_fps),
        "reachedEnd": reached,
        "scrollSteps": scroll_steps,
        "summary": {
            "editTexts": edit_count, "clickables": click_count,
            "labeledElements": text_count, "allLabels": all_labels[:50],
        },
        "hint": (
            f"Found {len(all_fps)} elements ({edit_count} inputs, {click_count} clickable) "
            f"across {scrolled} scroll steps. "
            + ("Reached end." if reached else "May be more beyond limit.")
        ),
    }
