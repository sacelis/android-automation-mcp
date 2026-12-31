from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import struct
import subprocess
import time
import xml.etree.ElementTree as ET
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from mcp.types import ImageContent, TextContent
from .pil_compat import PIL_AVAILABLE, Image, ImageDraw

from . import config
from . import device as dev
from . import emulator_local as emu_local
from . import session_scope
from . import text_entry as te
from . import view_tree as vt
from .view_tree import _ui_node_to_dict
from . import elements as el
from . import window as win
from . import analysis as analysis
from . import screenshot as sc
from . import resolver as res
from . import ui_diff as uid
from .models import (
    Annotation, ToastAnnotation, BoxAnnotation, ArrowAnnotation,
    AnnotationResult,
    ScreenshotResult, ScrollResult, ExploreScrollResult,
    SetTextResult, TapAndVerifyResult,
    SearchElementsResult, WaitForElementResult,
    SetupEmulatorResult, StartActivityResult,
    SnapshotResult, CompareScreenshotResult,
    ListDevicesResult, SelectDeviceResult, UnlockResult,
    AdbShellResult, ClearAppDataResult, InputPinResult, SqliteQueryResult,
    DeviceInfo, to_json, to_text,
)

ScreenshotDir = config.SCREENSHOT_DIR
ReferencesDir = ScreenshotDir / "references"

# ---- Global state ----
annotations_list: list[Annotation] = []


def _maybe_ui_diff(args: dict, action: Callable[[], list], before_xml: str | None = None,
                   on_before: Callable[[dict, bool], None] | None = None,
                   after_xml: list | None = None) -> list:
    """Run an interaction and report what it changed.

    **On by default** (`diff: false` disables): reading the tree, acting, then
    reading the tree again costs ~5.9 KB and two round trips per action; the
    inline diff is ~1.3 KB and needs no follow-up read.

    The before-snapshot comes from the snapshot cache when it is fresh (the last
    action's after-state), so a warm cache costs one dump instead of two.
    `diff_fresh: true` forces a real before-dump.

    Handlers that already read the screen pass it on: ``before_xml`` is a raw
    tree dumped by this call (used instead of the cache, being newer), and
    ``after_xml`` is a list the action may fill with a raw post-action tree.
    ``on_before(before, dumped_now)`` sees the before-snapshot before acting.
    """
    if args.get("diff") is False:
        result = action()
        uid.invalidate()
        return result

    before, dumped_now = None, True
    if before_xml:
        try:
            before = uid.snapshot_from_raw(before_xml)
        except ET.ParseError:
            pass  # dump again below
    if before is None and not args.get("diff_fresh"):
        before, dumped_now = uid.cached(), False
    if before is None:
        before, dumped_now = uid.snapshot(), True
    if on_before:
        on_before(before, dumped_now)
    result = action()
    uid.invalidate()
    if before_xml or on_before:
        # Reused dumps leave less than the activity cache's TTL between the two
        # snapshots; the after-state's activity must be read after the action.
        dev.forget_activity()
    after = uid.snapshot_from_raw(after_xml[-1]) if after_xml else uid.snapshot()
    diff_text = uid.render(before, after)
    first = result[0] if result else None
    if first is not None and hasattr(first, "text"):
        return [TextContent(type="text", text=f"{first.text}\n\n{diff_text}")]
    return [TextContent(type="text", text=diff_text)]

# ---- Activity tracking file ----
def _touch_activity_file():
    ser = dev.active_serial()
    d = ScreenshotDir / ser if ser else ScreenshotDir
    af = d / ".last_activity"
    af.parent.mkdir(parents=True, exist_ok=True)
    af.touch()


# ---- Handlers ----

def handle_screenshot(args: dict) -> list:
    global annotations_list
    png = sc.capture_screenshot()
    rendered, annotations_list = sc.render_annotations(png, annotations_list)

    # Optional downscale: a 1080p PNG is ~120 KB, and most layout checks do not
    # need full resolution. Requires Pillow; without it the raw PNG is returned.
    note = ""
    try:
        scale = float(args.get("scale", 1.0) or 1.0)
    except (TypeError, ValueError):
        scale = 1.0
    if 0.0 < scale < 1.0:
        if PIL_AVAILABLE:
            img = Image.open(io.BytesIO(rendered))
            size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
            buf = io.BytesIO()
            img.resize(size, Image.LANCZOS).save(buf, format="PNG", optimize=True)
            rendered = buf.getvalue()
            note = f", scaled to {size[0]}x{size[1]}"
        else:
            note = " (scale ignored: Pillow not installed)"

    ts = int(time.time() * 1000)
    path = ScreenshotDir / f"screenshot_{ts}.png"
    path.write_bytes(rendered)
    b64 = base64.b64encode(rendered).decode("ascii")
    return [
        ImageContent(type="image", data=b64, mimeType="image/png"),
        TextContent(type="text", text=f"Screenshot saved to {path} ({len(rendered)} bytes{note})"),
    ]


def handle_get_recovery_screenshot(args: dict) -> list:
    """Last resort: capture a screenshot for visual analysis."""
    png = sc.capture_screenshot()
    ts = int(time.time() * 1000)
    path = ScreenshotDir / f"recovery_{ts}.png"
    path.write_bytes(png)

    result = {
        "screenshot_path": str(path),
        "warning": "Screenshot is a last resort. The MCP is designed to work with "
                   "text-based context (UI tree, activity, screen description). "
                   "Use screenshots only when visual analysis is truly needed "
                   "(e.g., WebView, canvas, game screens).",
        "current_activity": "",
        "ui_tree": "",
    }

    try:
        result["current_activity"] = dev.quick_activity()
    except Exception:
        pass

    if args.get("include_ui_tree", False):
        try:
            xml_str = vt.get_view_xml()
            result["ui_tree"] = _summarize_ui_tree_for_recovery(xml_str)
        except Exception as e:
            result["ui_tree_error"] = str(e)

    return [TextContent(type="text", text=to_json(result))]


def _summarize_ui_tree_for_recovery(xml_str: str) -> str:
    """Produce a concise text summary of the UI tree for recovery context."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return ""
    lines = []
    naf_lines = []
    for child in root.iter():
        text = child.get("text", "")
        desc = child.get("content-desc", "")
        cls = child.get("class", "").rsplit(".", 1)[-1]
        clickable = child.get("clickable", "false") == "true"
        naf = child.get("NAF", "") == "true"
        bounds = child.get("bounds", "")
        label = text or desc
        if label:
            flags = ["clickable"] if clickable else []
            if naf:
                flags.append("naf")
            flag_str = f" [{', '.join(flags)}]" if flags else ""
            lines.append(f"- {label} ({cls}){flag_str}")
        elif clickable and naf:
            # Unlabeled icon-only button — still interactive. Surface it with
            # its CENTER point so the AI can tap(x, y) directly.
            from .view_tree import parse_bounds
            try:
                cx, cy = parse_bounds(bounds)
            except ValueError:
                cx, cy = 0, 0
            naf_lines.append(f"- unlabeled clickable ({cls}) at {cx},{cy} [naf]")
        if len(lines) >= 30:
            lines.append("  ... (truncated)")
            break
    if naf_lines:
        lines.append("")
        lines.append("Unlabeled clickables (NAF):")
        lines.extend(naf_lines[:6])
    return "\n".join(lines)


def handle_tap(args: dict) -> list:
    x, y = args["x"], args["y"]
    return _maybe_ui_diff(args, lambda: _do_tap(x, y))


def _do_tap(x: int, y: int) -> list:
    dev.get_device().shell(f"input tap {x} {y}", timeout=config.SHELL_TIMEOUT_NORMAL)
    return [TextContent(type="text", text=f"Tapped ({x}, {y})")]


def handle_swipe(args: dict) -> list:
    x1, y1 = args["x1"], args["y1"]
    x2, y2 = args["x2"], args["y2"]
    dur = args.get("duration_ms", 300)

    def _act() -> list:
        dev.get_device().shell(f"input swipe {x1} {y1} {x2} {y2} {dur}", timeout=config.SHELL_TIMEOUT_NORMAL)
        return [TextContent(type="text", text=f"Swiped ({x1},{y1}) \u2192 ({x2},{y2}) in {dur}ms")]
    return _maybe_ui_diff(args, _act)


def handle_scroll(args: dict) -> list:
    container = args.get("container")
    reuse: dict = {}  # pre_xml for perform_scroll, taken from the diff's before-state
    post: list[str] = []

    def _on_before(before: dict, dumped_now: bool) -> None:
        # perform_scroll compares pre_xml only inside a container (contentMoved).
        # There a cached tree may be stale, so let it dump a fresh one.
        if not container:
            reuse["pre_xml"] = before["xml"]
        elif dumped_now:
            reuse["pre_xml"] = before.get("raw_xml")

    def _act() -> list:
        result = analysis.perform_scroll(
            direction=args.get("direction", "down"),
            container_bounds=container,
            percentage=args.get("percentage", 0.85),
            speed=args.get("speed", "normal"),
            anchor=args.get("anchor", "center"),
            post_xml_out=post,
            **reuse,
        )
        return [TextContent(type="text", text=to_json(result))]
    return _maybe_ui_diff(args, _act, on_before=_on_before, after_xml=post)


# ---- Semantic interaction (label-first, resolver-backed) ----


def _tiebreak_field(r) -> dict:
    """The label-tiebreak note, present only when the resolver made one."""
    return {"tiebreak": r.tiebreak} if r.tiebreak else {}


def _parse_index(args: dict):
    """(index, error_reply): the optional `index` arg, or the error reply for a bad one."""
    try:
        return res.normalize_index(args.get("index")), None
    except res.InvalidIndex as exc:
        return None, TextContent(type="text", text=to_json({"status": "error", "message": str(exc)}))


def _not_found_reply(label: str, r) -> dict:
    """not_found reply; an out-of-range index also reports how many matches exist."""
    reply = {"status": "not_found", "label": label, "reason": r.reason}
    if getattr(r, "out_of_range", False):
        reply["matches"] = r.matches
    return reply


def _ambiguous_reply(label: str, r, **extra) -> dict:
    return {"status": "ambiguous", "label": label, "matches": r.all_matches,
            "hint": res.ambiguity_hint(r), **extra}


def handle_tap_text(args: dict) -> list:
    """Tap an element by its label — the MCP resolves it to a clickable target."""
    label = args.get("label", "").strip()
    if not label:
        return [TextContent(type="text", text=to_json({"status": "error", "message": "label is required"}))]
    index, bad = _parse_index(args)
    if bad:
        return [bad]
    xml = _lookup_tree()
    r = res.resolve(label, xml_str=xml, index=index)
    if not r.found:
        return [TextContent(type="text", text=to_json(_not_found_reply(label, r)))]
    if r.ambiguous:
        return [TextContent(type="text", text=to_json(_ambiguous_reply(
            label, r, message="Multiple matches — pass index, use a more specific label, or tap(x, y).")))]
    return _maybe_ui_diff(args, lambda: _do_tap_text(label, r), before_xml=xml)


def _do_tap_text(label: str, r) -> list:
    dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
    return [TextContent(type="text", text=to_json({
        "status": "tapped", "label": label, "x": r.x, "y": r.y,
        "bounds": r.bounds, "matches": r.matches, **_tiebreak_field(r)}))]


def _scroll_container_sig(container: str | None = None, direction: str = "down") -> tuple:
    """Fingerprint of the scroll container's visible children.

    Sorted set of (class, text, content-desc, x1, x2). Positions change while
    scrolling, so an identical signature across consecutive scrolls means the
    list truly can't move anymore — robust against the canScrollMore
    false-negative where a large swipe lands with the fold at the container
    edge while more content still exists below.
    """
    try:
        xml_str = vt.get_view_xml()
        root = ET.fromstring(xml_str)
        from .view_tree import collapse_xml
        collapsed = collapse_xml(root)
        sc = None
        for el in collapsed.iter():
            if el.tag == "node" and el.get("bounds", "") == (container or ""):
                sc = el
                break
        if sc is None:
            sc = analysis.find_primary_scroll_container(root, direction)
            if sc is not None:
                for el in collapsed.iter():
                    if el.tag == "node" and el.get("bounds", "") == sc.get("bounds", ""):
                        sc = el
                        break
        if sc is None:
            return ()
        sig = []
        for child in sc:
            if child.tag != "node":
                continue
            bm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", child.get("bounds", "") or "")
            x1 = bm.group(1) if bm else ""
            x2 = bm.group(3) if bm else ""
            sig.append((child.get("class", "").split(".")[-1] or "View",
                        child.get("text", ""),
                        child.get("content-desc", ""),
                        x1, x2))
        return tuple(sorted(sig))
    except Exception:
        return ()


def handle_scroll_to_text(args: dict) -> list:
    """Scroll until a label is visible, optionally tapping it."""
    label = args.get("label", "").strip()
    direction = args.get("direction", "down")
    max_scrolls = args.get("max_scrolls", 8)
    do_tap = args.get("tap", False)
    container = args.get("container")
    percentage = args.get("percentage", 0.85)
    if not label:
        return [TextContent(type="text", text=to_json({"status": "error", "message": "label is required"}))]
    index, bad = _parse_index(args)
    if bad:
        return [bad]

    r = res.resolve(label, index=index)
    scrolls = 0
    reached_end = False
    # Stop as soon as the label is found, or as soon as an index is out of range:
    # the label is on screen, just with fewer matches than requested, so scrolling
    # further cannot satisfy the request and would only move the list away.
    if not (r.found or getattr(r, "out_of_range", False)):
        prev_sig = _scroll_container_sig(container, direction)
        stable = 0
        for _ in range(max_scrolls):
            scroll_result = analysis.perform_scroll(
                direction=direction, container_bounds=container, percentage=percentage,
            )
            scrolls += 1
            r = res.resolve(label, index=index)
            if r.found or getattr(r, "out_of_range", False):
                break
            # Content-based end detection: stop only when two consecutive
            # scrolls leave the scroll container's children unchanged.
            cur_sig = _scroll_container_sig(container, direction)
            if cur_sig == prev_sig:
                stable += 1
                if stable >= 2:
                    reached_end = True
                    break
            else:
                stable = 0
            prev_sig = cur_sig
    if not r.found:
        return [TextContent(type="text", text=to_json({
            **_not_found_reply(label, r), "scrolls": scrolls,
            "reached_end": reached_end, "direction": direction}))]
    if r.ambiguous and do_tap:
        return [TextContent(type="text", text=to_json(_ambiguous_reply(label, r, scrolls=scrolls)))]

    tapped = False
    if do_tap and not r.ambiguous:
        dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
        tapped = True
    return [TextContent(type="text", text=to_json({
        "status": "found", "label": label, "x": r.x, "y": r.y,
        "bounds": r.bounds, "scrolls": scrolls, "tapped": tapped,
        **_tiebreak_field(r)}))]


def handle_scroll_to_end(args: dict) -> list:
    """Scroll until the end of a scrollable is reached, then report the last
    visible elements so the AI can see what's at the bottom without looping.

    Termination is CONTENT-based, not heuristic-based: we keep scrolling until
    two consecutive scrolls leave the scroll container's visible children
    unchanged (i.e. the list can't move anymore). This tolerates the
    canScrollMore false-negative where a large swipe lands with the fold
    exactly at the container edge while content still exists below.
    """
    direction = args.get("direction", "down")
    max_scrolls = args.get("max_scrolls", 15)
    container = args.get("container")
    percentage = args.get("percentage", 0.85)
    stability_required = args.get("stability_required", 2)

    def _render_container_tail() -> list[str]:
        """Render only the scroll container's children (the actual list items)."""
        try:
            xml_str = vt.get_view_xml()
            root = ET.fromstring(xml_str)
            from .view_tree import collapse_xml, build_ui_tree, _ui_node_to_md
            collapsed = collapse_xml(root)
            sc_el = None
            for el in collapsed.iter():
                if el.tag == "node" and el.get("bounds", "") == (container or ""):
                    sc_el = el
                    break
            if sc_el is None:
                return []
            tree = build_ui_tree(collapsed)
            target = sc_el.get("bounds", "")
            sc_node = None

            def _find_sc(node, target_bounds):
                if node.bounds and node.bounds == target_bounds:
                    return node
                for child in node.children:
                    hit = _find_sc(child, target_bounds)
                    if hit is not None:
                        return hit
                return None

            sc_node = _find_sc(tree, target)
            if sc_node is None:
                return []
            lines = []
            for child in sc_node.children:
                _ui_node_to_md(child, 0, lines)
            return lines
        except Exception:
            return []

    scrolls = 0
    reached_end = False
    last_result = {}
    stable_count = 0
    prev_sig = _scroll_container_sig(container, direction)
    for _ in range(max_scrolls):
        last_result = analysis.perform_scroll(
            direction=direction, container_bounds=container, percentage=percentage,
        )
        if "error" in last_result:
            return [TextContent(type="text", text=to_json({
                "status": "error", "message": last_result["error"],
                "scrolls": scrolls}))]
        scrolls += 1
        cur_sig = _scroll_container_sig(container, direction)
        if cur_sig == prev_sig:
            stable_count += 1
            if stable_count >= stability_required:
                reached_end = True
                break
        else:
            stable_count = 0
        prev_sig = cur_sig

    xml_str = vt.get_view_xml()
    root = ET.fromstring(xml_str)
    summary = analysis.build_tree_summary(root)
    summary_md = analysis.summary_to_markdown(summary)

    tail_lines = _render_container_tail()
    if not tail_lines:
        md = vt.xml_to_markdown(xml_str, window_z=win.get_top_window_z())
        tail_lines = [l for l in md.splitlines() if l.strip().startswith("-")][-25:]
    else:
        tail_lines = tail_lines[-25:]

    return [TextContent(type="text", text=to_json({
        "status": "ok" if reached_end else "reached_max_scrolls",
        "scrolls": scrolls,
        "reachedEnd": reached_end,
        "direction": direction,
        "canScrollMore": last_result.get("canScrollMore", {}),
        "screenDescription": summary_md,
        "lastVisibleElements": tail_lines,
    }))]


def handle_set_text_in(args: dict) -> list:
    """Focus a field by its label/placeholder and type into it."""
    label = args.get("label", "").strip()
    text = args.get("value", args.get("text", ""))
    if not label:
        return [TextContent(type="text", text=to_json({"status": "error", "message": "label is required"}))]
    index, bad = _parse_index(args)
    if bad:
        return [bad]
    xml = _lookup_tree()
    r = res.resolve_text_field(label, xml_str=xml, index=index)
    if not r.found:
        return [TextContent(type="text", text=to_json(_not_found_reply(label, r)))]
    if r.ambiguous:
        return [TextContent(type="text", text=to_json(_ambiguous_reply(label, r)))]

    device = dev.get_device()
    device.shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
    time.sleep(0.4)

    def _act() -> list:
        inner = handle_set_text({"text": text, "clear_text": True, "hide_keyboard": True},
                                lookup=(xml, r))
        inner_text = inner[0].text
        try:
            inner_data = json.loads(inner_text)
        except Exception:
            inner_data = {"steps": inner_text}
        return [TextContent(type="text", text=to_json({
            "status": "set", "label": label, "field": r.bounds, "value": text,
            **_tiebreak_field(r), **inner_data}))]
    return _maybe_ui_diff(args, _act)


def handle_tap_any(args: dict) -> list:
    """Tap the first of several labels that resolves to a unique target."""
    labels = args.get("labels", [])
    if not labels:
        return [TextContent(type="text", text=to_json({"status": "error", "message": "labels is required"}))]
    index, bad = _parse_index(args)
    if bad:
        return [bad]
    # One tree for every label and for the diff's before-state.
    xml = None if args.get("diff") is False else _lookup_tree()

    def _act() -> list:
        for label in labels:
            # A label with fewer matches than `index` is skipped, like an ambiguous one.
            r = res.resolve(label, xml_str=xml, index=index)
            if r.found and not r.ambiguous:
                dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
                return [TextContent(type="text", text=to_json({
                    "status": "tapped", "label": label, "x": r.x, "y": r.y,
                    "bounds": r.bounds, "tried": labels, **_tiebreak_field(r)}))]
        return [TextContent(type="text", text=to_json({"status": "not_found", "tried": labels}))]
    return _maybe_ui_diff(args, _act, before_xml=xml)


def handle_full_screen_tree(args: dict) -> list:
    result = analysis.full_screen_tree(
        max_scrolls=args.get("max_scrolls", 15),
        direction=args.get("direction", "down"),
        percentage=args.get("percentage", 0.6),
    )
    return [TextContent(type="text", text=result.get("tree", ""))]


def handle_long_screenshot(args: dict) -> list:
    result = sc.capture_long_screenshot(
        max_scrolls=args.get("max_scrolls", 15),
        direction=args.get("direction", "down"),
        percentage=args.get("percentage", 0.6),
    )
    img_bytes = Path(result["path"]).read_bytes()
    b64 = base64.b64encode(img_bytes).decode("ascii")
    return [
        ImageContent(type="image", data=b64, mimeType="image/png"),
        TextContent(type="text", text=f"Long screenshot saved to {result['path']} "
                    f"({result['width']}\u00d7{result['height']}px, "
                    f"{result['scrollsPerformed']} scrolls, "
                    f"{result['clickableElementsAnnotated']} clickable elements boxed)"),
    ]


def handle_explore_scroll(args: dict) -> list:
    result = analysis.explore_scroll(
        max_scrolls=args.get("max_scrolls", 5),
        direction=args.get("direction", "down"),
        percentage=args.get("percentage", 0.6),
    )
    return [TextContent(type="text", text=to_json(result))]


def handle_long_press(args: dict) -> list:
    x, y = args["x"], args["y"]
    dur = args.get("duration_ms", 1000)

    def _act() -> list:
        dev.get_device().shell(f"input swipe {x} {y} {x} {y} {dur}", timeout=config.SHELL_TIMEOUT_NORMAL)
        return [TextContent(type="text", text=f"Long press ({x}, {y}) for {dur}ms")]
    return _maybe_ui_diff(args, _act)


def handle_tap_and_verify(args: dict) -> list:
    x, y = args["x"], args["y"]
    wait_ms = args.get("wait_ms", 2000)
    expect = args.get("expect", {})
    return_tree = args.get("return_tree", False)

    def _snapshot():
        # One dump: derive the collapsed tree from the raw one we just took.
        tree_xml = vt.get_view_xml()
        collapsed_xml = ET.tostring(vt.collapse_xml(ET.fromstring(tree_xml)),
                                    encoding="unicode")
        root = ET.fromstring(collapsed_xml)
        md = vt.xml_to_markdown(tree_xml)
        wi = win.get_window_info()
        activity = dev.cached_activity()
        count = len(list(root.iter()))
        dialog = wi.get("hasDialog", False) or any(w.get("isDialog") for w in wi.get("windows", []))
        # Warm the diff cache from this dump: a following tap then diffs for free.
        uid.remember(uid.build_snapshot(collapsed_xml, window_info=wi, activity=activity))
        return {"tree_xml": collapsed_xml, "markdown": md, "window_info": wi,
                "activity": activity, "element_count": count, "has_dialog": dialog}

    before = _snapshot()
    dev.get_device().shell(f"input tap {x} {y}", timeout=config.SHELL_TIMEOUT_NORMAL)
    time.sleep(wait_ms / 1000.0)
    after = _snapshot()

    diff = {
        "activity_changed": before["activity"] != after["activity"],
        "dialog_changed": before["has_dialog"] != after["has_dialog"],
        "elements_before": before["element_count"],
        "elements_after": after["element_count"],
        "element_count_delta": after["element_count"] - before["element_count"],
        "windows_before": len(before["window_info"].get("windows", [])),
        "windows_after": len(after["window_info"].get("windows", [])),
    }

    def _screen_label(activity, markdown):
        lines = markdown.strip().split("\n")
        summary_lines = [l for l in lines if l.startswith("## Screen Summary") or l.startswith("- ")]
        return "; ".join(s.strip("- ") for s in summary_lines[:3] if s.strip("- ")) or activity

    diff["screen_before"] = _screen_label(before["activity"], before["markdown"])
    diff["screen_after"] = _screen_label(after["activity"], after["markdown"])

    results = {}
    all_passed = True

    if "dialog" in expect:
        want = bool(expect["dialog"])
        got = after["has_dialog"]
        passed = got == want
        results["dialog"] = {"expect": want, "got": got, "passed": passed}
        if not passed:
            all_passed = False

    if "element" in expect:
        try:
            matches = el.search_elements(after["tree_xml"], **expect["element"])
            passed = len(matches) > 0
            results["element"] = {
                "expect": expect["element"], "matches": len(matches), "passed": passed,
                "first_match": {"text": matches[0].get("text", ""), "bounds": matches[0].get("bounds", "")}
                if matches else None,
            }
            if not passed:
                all_passed = False
        except Exception as exc:
            results["element"] = {"error": str(exc), "passed": False}
            all_passed = False

    if "element_not" in expect:
        try:
            matches = el.search_elements(after["tree_xml"], **expect["element_not"])
            passed = len(matches) == 0
            results["element_not"] = {"expect": expect["element_not"], "matches": len(matches), "passed": passed}
            if not passed:
                all_passed = False
        except Exception as exc:
            results["element_not"] = {"error": str(exc), "passed": False}
            all_passed = False

    if "activity" in expect:
        passed = expect["activity"] in after["activity"]
        results["activity"] = {"expect": expect["activity"], "got": after["activity"], "passed": passed}
        if not passed:
            all_passed = False

    report = {"tapped": {"x": x, "y": y}, "expectations": results, "all_passed": all_passed, "diff": diff}
    if return_tree:
        report["view_tree"] = after["markdown"]
    return [TextContent(type="text", text=to_json(report))]


def _lookup_tree() -> str | None:
    """A tree for a label lookup, or None so the resolver dumps and reports."""
    try:
        return vt.get_view_xml()
    except Exception:
        return None


def handle_set_text(args: dict, lookup: tuple | None = None) -> list:
    """``lookup`` is (tree, target) when the caller already resolved and
    focused the field."""
    # label= focuses that field first, folding set_text_in into set_text.
    label = (args.get("label") or "").strip()
    index, bad = _parse_index(args)
    if bad:
        return [bad]
    xml, target = lookup or (None, None)
    if label:
        xml = _lookup_tree()
        r = res.resolve(label, xml_str=xml, index=index)
        if not r.found:
            return [TextContent(type="text", text=to_json(_not_found_reply(label, r)))]
        if r.ambiguous:
            return [TextContent(type="text", text=to_json(_ambiguous_reply(
                label, r, message="Multiple matches — pass index, a more specific label, or tap(x, y) first.")))]
        dev.get_device().shell(f"input tap {r.x} {r.y}", timeout=config.SHELL_TIMEOUT_FAST)
        time.sleep(0.2)
        target = r

    text = args["text"]
    do_clear = args.get("clear_text", True)
    do_hide = args.get("hide_keyboard", True)
    device = dev.get_device()
    steps = []

    cleared_unverified = False
    if do_clear:
        # As in flows/actions._set_text: leftovers are looked for after typing.
        reread = not text or bool(te.non_ascii_chars(text))
        old = dev.clear_focused_edittext(
            device, xml=xml, bounds=getattr(target, "bounds", None), verify=reread)
        cleared_unverified = bool(old) and not reread
        steps.append("cleared")

    try:
        te.select_path(text, device)
    except te.UnicodeEntryUnavailable as e:
        return [TextContent(type="text", text=to_json({
            "status": "error", "message": str(e), "text": text,
            "unsupported": e.chars}))]

    def _act() -> list:
        try:
            res_ = te.enter_text(device, text, target=target,
                                 cleared_unverified=cleared_unverified)
        except te.TextEntryError as e:
            return [TextContent(type="text", text=to_json({
                "status": "error", "message": str(e), "text": text, "steps": steps}))]
        steps.append("text_input")
        steps.append(f"typing_path={res_['path']}")
        if res_["note"]:
            steps.append(res_["note"])

        # Dismiss keyboard (BACK-key; the focused IME swallows it and only hides —
        # the app window never navigates. Verified live on a Compose app.).
        if do_hide:
            hide_result = dev.hide_keyboard(device)
            if hide_result.get("hidden"):
                steps.append("keyboard_hidden")
            else:
                steps.append("keyboard_not_hidden")
            steps.append(f"hide_method={hide_result.get('method')}")

        result = SetTextResult(
            text=text, clear_text=do_clear, hide_keyboard=do_hide, steps=steps,
        )
        return [TextContent(type="text", text=result.to_text())]
    return _maybe_ui_diff(args, _act)


def handle_press_key(args: dict) -> list:
    key = args["key"]
    if key.isdigit():
        code = int(key)
    else:
        code = config.KEYCODES.get(key.upper())
        if code is None:
            return [TextContent(type="text", text=f"Unknown key: {key}. Known: {', '.join(config.KEYCODES)}")]

    def _act() -> list:
        dev.get_device().shell(f"input keyevent {code}", timeout=config.SHELL_TIMEOUT_FAST)
        return [TextContent(type="text", text=f"Pressed key: {key} (code={code})")]
    return _maybe_ui_diff(args, _act)


def search_elements_result(xml_str: str, args: dict) -> str:
    """Build the `search_elements` response. Pure — testable without a device.

    Compact by default: one line per match (``compact_match``) instead of a
    20-key record. A 46-match unfiltered search used to return 24.5 KB; with a
    default ``limit`` of 10 compact lines it is ~1 KB.
    """
    results = el.search_elements(
        xml_str,
        text=args.get("text"),
        resource_id=args.get("id"),
        content_desc=args.get("content_desc"),
        class_type=args.get("class_type"),
        clickable=args.get("clickable"),
        enabled=args.get("enabled"),
    )

    # limit=0 means "all" (the transport cap still applies).
    limit = args.get("limit", 10)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 10
    detail = bool(args.get("detail", False))

    if not results:
        return to_json({"found": False, "count": 0, "matches": []})

    returned = results if limit <= 0 else results[:limit]

    if detail:
        matches: list = returned
    else:
        matches = [el.compact_match(r) for r in returned]

    resp = {
        "found": True,
        "count": len(results),
        "returned": len(returned),
        "matches": matches,
    }
    if len(returned) < len(results):
        resp["truncated"] = True
        resp["hint"] = (
            f"showing {len(returned)} of {len(results)}; narrow the filters, "
            "raise limit, or pass detail=true for full records"
        )
    return to_json(resp)


def handle_search_elements(args: dict) -> list:
    xml_str = vt.get_view_xml_collapsed()
    do_click = args.get("click", False)

    if do_click:
        results = el.search_elements(
            xml_str,
            text=args.get("text"),
            resource_id=args.get("id"),
            content_desc=args.get("content_desc"),
            class_type=args.get("class_type"),
            clickable=args.get("clickable"),
            enabled=args.get("enabled"),
        )
        if len(results) == 1:
            match = results[0]
            x, y = match["x"], match["y"]
            dev.get_device().shell(f"input tap {x} {y}", timeout=config.SHELL_TIMEOUT_NORMAL)
            return [TextContent(type="text", text=to_json({
                "clicked": True, "x": x, "y": y,
                "match": el.compact_match(match), "total_matches": 1,
            }))]

    text = search_elements_result(xml_str, args)
    if do_click:
        # Multi-match: keep the click warning, but never the full records.
        payload = json.loads(text)
        payload["click_warning"] = (
            f"click=true ignored: {payload.get('count', 0)} matches. "
            "Refine the criteria to a single match."
        )
        text = to_json(payload)
    return [TextContent(type="text", text=text)]


def handle_get_view_tree(args: dict) -> list:
    xml_str = vt.get_view_xml()
    root = ET.fromstring(xml_str)
    summary = analysis.build_tree_summary(root)
    summary_md = analysis.summary_to_markdown(summary)
    md = vt.xml_to_markdown(xml_str, window_z=win.get_top_window_z())
    return [TextContent(type="text", text=summary_md + md)]


def handle_get_view_tree_unified(args: dict) -> list:
    fmt = (args.get("format") or "markdown").lower()
    if fmt == "xml":
        return handle_view_tree_xml(args)
    if fmt == "summary":
        xml_str = vt.get_view_xml()
        root = ET.fromstring(xml_str)
        summary = analysis.build_tree_summary(root)
        return [TextContent(type="text", text=analysis.summary_to_markdown(summary))]
    if fmt == "objects":
        # Return structured JSON for programmatic access
        xml_str = vt.get_view_xml()
        root = ET.fromstring(xml_str)
        tree = vt.build_ui_tree(root)
        window_z = win.get_top_window_z()
        if window_z is not None:
            vt.attach_window_z(tree, window_z)
        # Skip the root when it's a full-screen Container
        if tree.type == "Container" and tree.bounds and vt._is_full_screen(tree.bounds):
            obj = {"nodes": [_ui_node_to_dict(c) for c in tree.children]}
        else:
            obj = {"nodes": [_ui_node_to_dict(tree)]}
        # Add screen metadata
        try:
            device = dev.get_device()
            info = _fetch_device_info(device)
            obj["screen"] = {
                "width": int(info.resolution.split("x")[0]) if "x" in str(info.resolution) else None,
                "height": int(info.resolution.split("x")[1]) if "x" in str(info.resolution) else None,
                "density": info.dpi if isinstance(info.dpi, int) else None,
                "model": info.model,
                "sdk": info.sdk,
            }
        except Exception:
            pass
        return [TextContent(type="text", text=to_json(obj))]
    extended = args.get("extended", False)
    if extended:
        result = analysis.full_screen_tree(
            max_scrolls=args.get("max_scrolls", 15),
            direction=args.get("direction", "down"),
            percentage=args.get("percentage", 0.6),
        )
        return [TextContent(type="text", text=result.get("tree", ""))]
    xml_str = vt.get_view_xml()
    root = ET.fromstring(xml_str)
    summary = analysis.build_tree_summary(root)
    summary_md = analysis.summary_to_markdown(summary)
    md = vt.xml_to_markdown(xml_str, window_z=win.get_top_window_z())
    return [TextContent(type="text", text=summary_md + md)]


def handle_view_tree_xml(args: dict) -> list:
    xml_str = vt.get_view_xml()
    from . import payload as _payload
    cap = _payload.cap_text(xml_str, limit=args.get("max_bytes", 12000), tool="view_tree_xml")
    return [TextContent(type="text", text=cap.text)]


def handle_get_compose_tree(args: dict) -> list:
    xml_str = vt.get_view_xml()
    root = ET.fromstring(xml_str)
    tree = vt.xml_to_compose_tree(root)
    summary = analysis.build_tree_summary(root)
    tree["_summary"] = summary
    return [TextContent(type="text", text=to_json(tree))]


def handle_get_window_info(args: dict) -> list:
    info = win.get_window_info()
    return [TextContent(type="text", text=to_json(info))]


def handle_diagnose_ui(args: dict) -> list:
    xml_str = vt.get_view_xml_collapsed()
    root = ET.fromstring(xml_str)
    report = analysis.diagnose_ui(root)
    return [TextContent(type="text", text=report)]


def handle_find_element(args: dict) -> list:
    xml_str = vt.get_view_xml_collapsed()
    root = ET.fromstring(xml_str)
    for key in ("id", "text", "content_desc"):
        value = args.get(key)
        if not value:
            continue
        results = vt.find_in_xml(xml_str, key, value)
        if results:
            match_el = results[0]
            if match_el.get("clickable", "") != "true":
                ancestor = vt.find_clickable_ancestor(match_el, root)
                if ancestor is not None:
                    match_el = ancestor
            info = el.element_to_info(match_el)
            search_text = match_el.get("text", "")
            child_texts = vt.collect_child_text(match_el, max_chars=100)
            if child_texts and not search_text:
                info["label"] = " | ".join(child_texts)
            return [TextContent(type="text", text=to_json(info))]
    return [TextContent(type="text", text=f"Element not found. Searched: { {k: v for k, v in args.items() if v} }")]


def handle_wait_for_element(args: dict) -> list:
    target_id = args.get("id")
    target_text = args.get("text")
    target_desc = args.get("content_desc")
    timeout = args.get("timeout_ms", 30000)
    deadline = time.monotonic() + timeout / 1000
    search_desc = (
        f"id={target_id}" if target_id else
        f"text={target_text}" if target_text else
        f"desc={target_desc}"
    )
    while time.monotonic() < deadline:
        xml_str = vt.get_view_xml_collapsed()
        results = el.search_elements(xml_str, resource_id=target_id, text=target_text, content_desc=target_desc)
        if results:
            match = results[0]
            return [TextContent(type="text", text=to_json({
                "found": True, "bounds": match["bounds"], "x": match["x"], "y": match["y"],
                "text": match["text"], "resource_id": match["resource_id"],
                "content_desc": match["content_desc"], "class": match["class"],
                "clickable": match["clickable"],
            }))]
        time.sleep(0.5)
    return [TextContent(type="text", text=f"Timed out after {timeout}ms waiting for element: {search_desc}")]


def _silent_install(device, apk_path: str) -> None:
    """Install an APK without letting the library write to stdout.

    adbutils' install() dprints its progress ("push apk to device: ...",
    "install to android system ...", "successfully installed, time used
    ...") and its failure path prints "Failure <reason>" — on fd 1, which
    for this process is the stdio JSON-RPC channel, not a console. The
    stray lines corrupted the protocol stream until the client killed the
    connection (#27). `silent=True` mutes every dprint; `nolaunch=True`
    skips adbutils' own app_start because this package launches and waits
    in its own supervised step.
    """
    device.install(apk_path, flags=["-r", "-d"], silent=True, nolaunch=True)


def handle_install_apk(args: dict) -> list:
    apk_path = args["apk_path"]
    do_launch = args.get("launch", True)
    do_wipe = args.get("wipe_data", False)
    do_reinstall = args.get("force_reinstall", True)
    wait_for_ready_ms = args.get("wait_for_ready_ms", 15000)

    # Defense in depth (#31): force_reinstall uninstalls (app data gone) and
    # wipe_data clears it. With several sessions sharing this MCP process, an
    # implicit device could be another session's phone — demand a serial.
    if do_wipe or do_reinstall:
        what = "install_apk wipe_data" if do_wipe else "install_apk force_reinstall"
        dev.require_explicit_device(what)

    if not Path(apk_path).exists():
        return [TextContent(type="text", text=f"APK not found: {apk_path}")]

    device = dev.get_device()
    steps: list[str] = []
    warnings: list[str] = []

    pkg_name = _resolve_package_name(apk_path)
    if not pkg_name:
        # Previously this was silent: every `if pkg_name` block below was skipped
        # and the call still reported success. Say it out loud instead.
        skipped = [
            name
            for name, wanted in (
                ("uninstall", do_reinstall),
                ("wipe_data", do_wipe),
                ("launch", do_launch),
            )
            if wanted
        ]
        steps.append("package_unresolved")
        warnings.append(
            "Could not determine the package name from the APK (no usable aapt/aapt2 and the "
            "binary manifest could not be parsed): skipped "
            + (", ".join(skipped) if skipped else "nothing")
            + ". The APK was still pushed with 'adb install -r'."
        )

    # data_preserved: False once the old package/data was really removed,
    # True when an uninstall was attempted and failed, None when not attempted.
    data_preserved: bool | None = None
    uninstall_error: str | None = None

    if do_reinstall and pkg_name:
        try:
            device.uninstall(pkg_name)
            remaining = device.shell(
                f"pm path {pkg_name}", timeout=config.SHELL_TIMEOUT_NORMAL,
            ).strip()
            if "package:" in remaining:
                uninstall_error = f"package still installed after uninstall: {remaining[:200]}"
                data_preserved = True
                steps.append("uninstall_failed")
                warnings.append(
                    f"uninstall did not remove {pkg_name} — its app data survives, and a "
                    "different signing key will still fail with INSTALL_FAILED_UPDATE_INCOMPATIBLE."
                )
            else:
                data_preserved = False
                steps.append("uninstalled_previous")
        except Exception as exc:
            uninstall_error = f"{type(exc).__name__}: {exc}"[:300]
            data_preserved = True
            steps.append("uninstall_failed")
            warnings.append(
                f"uninstall of {pkg_name} failed ({uninstall_error}) — existing app data was "
                "NOT removed; a signature mismatch will surface on install."
            )

    dev.log("INFO", f"install_apk: {apk_path} package={pkg_name or 'unresolved'} "
                    f"reinstall={do_reinstall} wipe={do_wipe} launch={do_launch}")
    install_started = time.time()
    installed = False
    install_error: str | None = None
    try:
        _silent_install(device, apk_path)
        installed = True
        steps.append("installed")
    except Exception as exc:
        install_error = f"{type(exc).__name__}: {exc}"[:600]
        dev.log("WARN", f"install_apk failed: {install_error[:300]}")

    if installed and do_wipe and pkg_name:
        try:
            device.shell(f"pm clear {pkg_name}", timeout=config.SHELL_TIMEOUT_NORMAL)
            data_preserved = False
            steps.append("data_wiped")
        except Exception as exc:
            steps.append("wipe_failed")
            warnings.append(f"wipe_data failed ({type(exc).__name__}: {exc}) — app data was kept.")

    launched = False
    current_activity = ""
    if installed and do_launch and pkg_name:
        try:
            result = device.shell(
                f"cmd package resolve-activity --brief {pkg_name}", timeout=config.SHELL_TIMEOUT_NORMAL,
            ).strip()
            if result and "No activities found" not in result:
                component = _parse_resolve_activity(result)
                if component:
                    supervised = dev.launch_and_supervise(
                        component, package_hint=pkg_name,
                        timeout=max(5, wait_for_ready_ms // 1000),
                    )
                    current_activity = supervised.get("current_activity", "")
                    if supervised.get("status") == "ok":
                        launched = True
                        steps.append("launched")
                    else:
                        steps.append("launch_failed")
        except Exception:
            steps.append("launch_failed")

    result_payload = {
        "installed": apk_path,
        "installed_ok": installed,
        "steps": steps,
        "package": pkg_name,
        "data_preserved": data_preserved,
    }
    if uninstall_error:
        result_payload["uninstall_error"] = uninstall_error
    if install_error:
        result_payload["error"] = install_error
        if "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in install_error or "signatures do not match" in install_error:
            result_payload["hint"] = (
                "The existing install was signed with a different key. Re-run with "
                "force_reinstall=true (after checking that losing this app's local data is "
                "acceptable), or build the APK with the key the device already has."
            )
    if warnings:
        result_payload["warnings"] = warnings
    if do_launch:
        result_payload["foreground"] = launched
        result_payload["current_activity"] = current_activity
    dev.log("INFO", f"install_apk done in {time.time() - install_started:.1f}s: "
                    f"installed={installed} steps={steps}")
    return [TextContent(type="text", text=to_json(result_payload))]


def _sdk_roots() -> list[Path]:
    """Android SDK roots to search, env-driven first (no hardcoded /home/<user> paths)."""
    roots: list[Path] = []
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_SDK_HOME"):
        raw = os.environ.get(var, "").strip()
        if raw:
            roots.append(Path(raw).expanduser())
    roots.extend([
        Path.home() / "Android" / "Sdk",
        Path.home() / "Library" / "Android" / "sdk",
        Path("/usr/lib/android-sdk"),
        Path("/opt/android-sdk"),
    ])
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _version_key(name: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", name)) or (0,)


@lru_cache(maxsize=None)
def _find_build_tool(name: str) -> str | None:
    """Locate an SDK build-tool binary (aapt/aapt2), newest build-tools first, then PATH."""
    candidates: list[Path] = []
    for root in _sdk_roots():
        build_tools = root / "build-tools"
        try:
            versions = [d for d in build_tools.iterdir() if d.is_dir()]
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        for version_dir in sorted(versions, key=lambda p: _version_key(p.name), reverse=True):
            candidates.append(version_dir / name)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def _package_from_apk(apk_full: str) -> str | None:
    """Read the package name straight out of the APK's binary AndroidManifest.xml.

    Used when no aapt/aapt2 is available. Minimal AXML reader: string pool +
    the <manifest package="..."> attribute. Returns None on anything unexpected.
    """
    try:
        with zipfile.ZipFile(apk_full) as archive:
            data = archive.read("AndroidManifest.xml")
    except (KeyError, OSError, zipfile.BadZipFile):
        return None
    return _package_from_binary_manifest(data)


_AXML_XML = 0x0003
_AXML_STRING_POOL = 0x0001
_AXML_START_ELEMENT = 0x0102
_AXML_UTF8_FLAG = 1 << 8
_AXML_TYPE_STRING = 0x03


def _axml_len_utf16(buf: bytes, offset: int) -> tuple[int, int]:
    length = struct.unpack_from("<H", buf, offset)[0]
    offset += 2
    if length & 0x8000:
        length = ((length & 0x7FFF) << 16) | struct.unpack_from("<H", buf, offset)[0]
        offset += 2
    return length, offset


def _axml_len_utf8(buf: bytes, offset: int) -> tuple[int, int]:
    length = buf[offset]
    offset += 1
    if length & 0x80:
        length = ((length & 0x7F) << 8) | buf[offset]
        offset += 1
    return length, offset


def _decode_string_pool(chunk: bytes) -> list[str]:
    string_count, style_count, flags, strings_start, _styles_start = struct.unpack_from(
        "<IIIII", chunk, 8,
    )
    offsets = struct.unpack_from(f"<{string_count}I", chunk, 28)
    pool = chunk[strings_start:]
    utf8 = bool(flags & _AXML_UTF8_FLAG)
    strings: list[str] = []
    for start in offsets:
        try:
            if utf8:
                _, pos = _axml_len_utf8(pool, start)  # length in UTF-16 units (unused)
                byte_len, pos = _axml_len_utf8(pool, pos)
                strings.append(pool[pos:pos + byte_len].decode("utf-8", "replace"))
            else:
                char_len, pos = _axml_len_utf16(pool, start)
                strings.append(pool[pos:pos + char_len * 2].decode("utf-16-le", "replace"))
        except (IndexError, struct.error, UnicodeDecodeError):
            strings.append("")
    return strings


def _package_from_binary_manifest(data: bytes) -> str | None:
    if len(data) < 8:
        return None
    chunk_type, header_size, total_size = struct.unpack_from("<HHI", data, 0)
    if chunk_type != _AXML_XML:
        return None
    strings: list[str] | None = None
    offset = header_size
    end = min(len(data), total_size or len(data))
    while offset + 8 <= end:
        chunk_type, _chunk_header_size, chunk_size = struct.unpack_from("<HHI", data, offset)
        if chunk_size < 8:
            return None
        chunk = data[offset:offset + chunk_size]
        if chunk_type == _AXML_STRING_POOL and strings is None:
            try:
                strings = _decode_string_pool(chunk)
            except (struct.error, IndexError):
                return None
        elif chunk_type == _AXML_START_ELEMENT and strings:
            name_index = struct.unpack_from("<I", chunk, 20)[0]
            element = strings[name_index] if name_index < len(strings) else ""
            if element == "manifest":
                attr_start = struct.unpack_from("<H", chunk, 24)[0]
                attr_size = struct.unpack_from("<H", chunk, 26)[0] or 20
                attr_count = struct.unpack_from("<H", chunk, 28)[0]
                # attributeStart is relative to the attrExt struct (after line/comment).
                attr_base = 16 + attr_start
                for index in range(attr_count):
                    attr = attr_base + index * attr_size
                    if attr + 20 > len(chunk):
                        break
                    _ns_index, name_at, raw_index = struct.unpack_from("<III", chunk, attr)
                    if name_at >= len(strings) or strings[name_at] != "package":
                        continue
                    if raw_index != 0xFFFFFFFF and raw_index < len(strings) and strings[raw_index]:
                        return strings[raw_index]
                    data_type = chunk[attr + 15]
                    data_value = struct.unpack_from("<I", chunk, attr + 16)[0]
                    if data_type == _AXML_TYPE_STRING and data_value < len(strings):
                        return strings[data_value] or None
                    return None
        offset += chunk_size
    return None


def _resolve_package_name(apk_path: str) -> str | None:
    """Resolve the package name from an APK file.

    Order: host aapt (SDK roots from ANDROID_HOME/ANDROID_SDK_ROOT, then PATH),
    host aapt2, the APK's binary manifest, then on-device aapt.

    SDK discovery must stay environment-driven: hardcoding `~/Android/Sdk` made this
    return None wherever the SDK lived elsewhere, and handle_install_apk silently
    skipped uninstall/wipe/launch as a result.
    """
    apk_full = str(Path(apk_path).resolve())

    aapt = _find_build_tool("aapt")
    if aapt:
        try:
            out = subprocess.run(
                [aapt, "dump", "badging", apk_full],
                capture_output=True, text=True, timeout=60,
            ).stdout
            match = re.search(r"package:\s+name='([^']+)'", out)
            if match:
                return match.group(1)
        except (OSError, subprocess.SubprocessError):
            pass

    aapt2 = _find_build_tool("aapt2")
    if aapt2:
        try:
            out = subprocess.run(
                [aapt2, "dump", "packagename", apk_full],
                capture_output=True, text=True, timeout=60,
            ).stdout.strip()
            if re.fullmatch(r"[A-Za-z][\w.]*", out):
                return out
        except (OSError, subprocess.SubprocessError):
            pass

    from_manifest = _package_from_apk(apk_full)
    if from_manifest:
        return from_manifest

    # Last resort: aapt inside the device (emulators/eng builds)
    try:
        device = dev.get_device()
        out = device.shell(f"aapt dump badging '{apk_path}'", timeout=30)
        match = re.search(r"package:\s+name='([^']+)'", out)
        if match:
            return match.group(1)
    except Exception:
        pass

    return None


def _parse_resolve_activity(raw: str) -> str | None:
    """Parse the output of 'cmd package resolve-activity --brief'.

    On Android 13+, the output has two lines:
        priority=0 preferredOrder=0 match=0x108000 ...
        com.example.app/.MainActivity

    We need the component line (matching package.name/.ActivityName).
    """
    for line in raw.strip().split("\n"):
        stripped = line.strip()
        # Component line looks like: com.example.app/.MainActivity
        if re.match(r"^[\w.]+/[\w.]+$", stripped):
            return stripped
    return None


def handle_uninstall_app(args: dict) -> list:
    pkg = args["package_name"]
    device = dev.get_device()
    result = device.uninstall(pkg)
    return [TextContent(type="text", text=f"Uninstalled {pkg}: {result}")]


def handle_start_activity(args: dict) -> list:
    component = args["component"]
    pkg = component.split("/")[0] if "/" in component else ""
    result = dev.launch_and_supervise(component, package_hint=pkg)
    return [TextContent(type="text", text=to_json({"component": component, **result}))]


def handle_get_current_activity(args: dict) -> list:
    return [TextContent(type="text", text=dev.cached_activity())]


def _fetch_device_info(device) -> DeviceInfo:
    model = device.prop.get("ro.product.model", "unknown")
    sdk = device.prop.get("ro.build.version.sdk", "unknown")
    size = device.shell("wm size", timeout=config.SHELL_TIMEOUT_FAST).strip().split(": ")[-1]
    dpi = device.shell("wm density", timeout=config.SHELL_TIMEOUT_FAST).strip().split(": ")[-1]
    return DeviceInfo(
        model=model,
        sdk=int(sdk) if sdk.isdigit() else sdk,
        resolution=size,
        dpi=int(dpi) if dpi.isdigit() else dpi,
        serial=device.serial,
    )


def handle_get_device_info(args: dict) -> list:
    info = _fetch_device_info(dev.get_device())
    return [TextContent(type="text", text=info.to_text())]


# ---- Annotation tools ----

def handle_annotate_toast(args: dict) -> list:
    duration = args.get("duration_screenshots", 3)
    annotations_list.append(
        ToastAnnotation(
            remaining=duration,
            message=args["message"],
            x=args["x"],
            y=args["y"],
            level=args.get("level", "info"),
        )
    )
    result = AnnotationResult(
        action="added",
        annotation_type="toast",
        count=1,
        details=f"'{args['message']}' at ({args['x']},{args['y']}), {duration} screenshots",
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_annotate_box(args: dict) -> list:
    annotations_list.append(
        BoxAnnotation(
            remaining=3,
            x1=args["x1"], y1=args["y1"],
            x2=args["x2"], y2=args["y2"],
            label=args["label"],
            color=args.get("color", "red"),
        )
    )
    result = AnnotationResult(
        action="added",
        annotation_type="box",
        count=1,
        details=f"'{args['label']}' [{args.get('color', 'red')}] ({args['x1']},{args['y1']})-({args['x2']},{args['y2']})",
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_annotate_arrow(args: dict) -> list:
    annotations_list.append(
        ArrowAnnotation(
            remaining=3,
            from_x=args["from_x"], from_y=args["from_y"],
            to_x=args["to_x"], to_y=args["to_y"],
            label=args["label"],
            color=args.get("color", "#ff9800"),
            label_bg=args.get("label_bg", True),
        )
    )
    result = AnnotationResult(
        action="added",
        annotation_type="arrow",
        count=1,
        details=f"'{args['label']}' ({args['from_x']},{args['from_y']})\u2192({args['to_x']},{args['to_y']})",
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_clear_annotations(args: dict) -> list:
    count = len(annotations_list)
    annotations_list.clear()
    result = AnnotationResult(
        action="cleared",
        count=count,
        details=f"Cleared {count} annotation{'s' if count != 1 else ''}",
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_get_annotations(args: dict) -> list:
    if not annotations_list:
        result = AnnotationResult(
            action="listed",
            count=0,
            details="No active annotations",
        )
        return [TextContent(type="text", text=result.to_text())]
    lines = []
    for i, a in enumerate(annotations_list):
        rem = a.remaining
        kind = type(a).__name__
        lines.append(f"[{i}] {kind} \u2014 {rem} screenshots remaining")
        if isinstance(a, ToastAnnotation):
            lines.append(f"    '{a.message}' at ({a.x},{a.y}) [{a.level}]")
        elif isinstance(a, BoxAnnotation):
            lines.append(f"    '{a.label}' box ({a.x1},{a.y1})-({a.x2},{a.y2}) [{a.color}]")
        elif isinstance(a, ArrowAnnotation):
            lines.append(f"    '{a.label}' arrow ({a.from_x},{a.from_y})\u2192({a.to_x},{a.to_y})")
    result = AnnotationResult(
        action="listed",
        count=len(annotations_list),
        details="\n".join(lines),
    )
    return [TextContent(type="text", text=result.to_text())]


# ---- Screenshot comparison / references ----

def handle_compare_screenshot(args: dict) -> list:
    ref_name = args["reference_name"]
    threshold = args.get("threshold", 0.95)

    ref_path = ReferencesDir / f"{ref_name}.png"
    if not ref_path.exists():
        available = [p.stem for p in ReferencesDir.glob("*.png")]
        return [TextContent(type="text", text=f"Reference '{ref_name}' not found. Available: {', '.join(available) if available else '(none)'}")]

    if not PIL_AVAILABLE:
        return [TextContent(
            type="text",
            text="Screenshot comparison requires Pillow (pip install pillow). "
                 "Capturing and saving references still work.",
        )]

    ref_bytes = ref_path.read_bytes()
    current = sc.capture_screenshot()
    ref_img = Image.open(io.BytesIO(ref_bytes)).convert("RGB")
    cur_img = Image.open(io.BytesIO(current)).convert("RGB")

    if ref_img.size != cur_img.size:
        return [TextContent(type="text", text=f"Size mismatch: reference {ref_img.size} vs current {cur_img.size}")]

    ref_pixels = ref_img.load()
    cur_pixels = cur_img.load()
    w, h = ref_img.size
    total = w * h
    diff_pixels = 0

    for y in range(h):
        for x in range(w):
            r1, g1, b1 = ref_pixels[x, y]
            r2, g2, b2 = cur_pixels[x, y]
            if abs(r1 - r2) > 30 or abs(g1 - g2) > 30 or abs(b1 - b2) > 30:
                diff_pixels += 1

    similarity = 1.0 - (diff_pixels / total)
    match = similarity >= threshold

    diff_img = cur_img.copy()
    diff_draw = ImageDraw.Draw(diff_img)
    for y in range(0, h, 4):
        for x in range(0, w, 4):
            r1, g1, b1 = ref_pixels[x, y]
            r2, g2, b2 = cur_pixels[x, y]
            if abs(r1 - r2) > 30 or abs(g1 - g2) > 30 or abs(b1 - b2) > 30:
                diff_draw.rectangle([x, y, x + 3, y + 3], fill="red")

    diff_buf = io.BytesIO()
    diff_img.save(diff_buf, format="PNG")
    diff_b64 = base64.b64encode(diff_buf.getvalue()).decode("ascii")

    result = CompareScreenshotResult(
        match=match,
        similarity=round(similarity, 4),
        threshold=threshold,
        diff_pixels=diff_pixels,
        total_pixels=total,
        diff_percent=round(diff_pixels / total * 100, 2),
    )
    return [
        TextContent(type="text", text=result.to_text()),
        ImageContent(type="image", data=diff_b64, mimeType="image/png"),
    ]


def handle_save_reference(args: dict) -> list:
    ref_name = args["name"]
    png = sc.capture_screenshot()
    ref_path = ReferencesDir / f"{ref_name}.png"
    ReferencesDir.mkdir(parents=True, exist_ok=True)
    ref_path.write_bytes(png)
    return [TextContent(type="text", text=f"Saved reference '{ref_name}' ({len(png)} bytes) \u2192 {ref_path}")]


def handle_list_references(args: dict) -> list:
    refs = sorted(ReferencesDir.glob("*.png"))
    if not refs:
        return [TextContent(type="text", text="No saved references")]
    lines = [f"{p.stem} ({p.stat().st_size} bytes)" for p in refs]
    return [TextContent(type="text", text="\n".join(lines))]


def handle_delete_reference(args: dict) -> list:
    ref_name = args["name"]
    ref_path = ReferencesDir / f"{ref_name}.png"
    if ref_path.exists():
        ref_path.unlink()
        return [TextContent(type="text", text=f"Deleted reference '{ref_name}'")]
    return [TextContent(type="text", text=f"Reference '{ref_name}' not found")]


# ---- Snapshots ----

def handle_save_snapshot(args: dict) -> list:
    snapshot_name = args["name"]
    try:
        info = dev.api_snapshot_save(config.EMULATOR_SESSION, snapshot_name)
        result = SnapshotResult(
            status="saved", snapshot=snapshot_name,
            session=config.EMULATOR_SESSION, serial=config.EMULATOR_SERIAL,
            detail=info.get("detail", ""),
        )
    except RuntimeError as exc:
        try:
            out = dev.get_device().shell(f"emu avd snapshot save {snapshot_name}", timeout=60)
            result = SnapshotResult(
                status="saved (direct ADB)", snapshot=snapshot_name,
                serial=config.EMULATOR_SERIAL, detail=out.strip(),
            )
        except Exception as exc2:
            return [TextContent(type="text", text=f"Failed to save snapshot '{snapshot_name}': API error: {exc}, ADB error: {exc2}")]
    return [TextContent(type="text", text=result.to_text())]


def handle_load_snapshot(args: dict) -> list:
    snapshot_name = args["name"]
    # Snapshot load restarts the emulator — its cached handle goes stale.
    dev.reset_device_cache(config.EMULATOR_SERIAL)
    try:
        info = dev.api_snapshot_load(config.EMULATOR_SESSION, snapshot_name)
        result = SnapshotResult(
            status="loaded", snapshot=snapshot_name,
            session=config.EMULATOR_SESSION, serial=config.EMULATOR_SERIAL,
            detail=info.get("detail", ""),
            note="Emulator restarted. Next tool call will wait for boot.",
        )
    except RuntimeError as exc:
        try:
            out = dev.get_device().shell(f"emu avd snapshot load {snapshot_name}", timeout=60)
            result = SnapshotResult(
                status="loaded (direct ADB)", snapshot=snapshot_name,
                serial=config.EMULATOR_SERIAL, detail=out.strip(),
            )
        except Exception as exc2:
            return [TextContent(type="text", text=f"Failed to load snapshot '{snapshot_name}': API error: {exc}, ADB error: {exc2}")]
    return [TextContent(type="text", text=result.to_text())]


def handle_list_snapshots(args: dict) -> list:
    try:
        result = dev.get_device().shell("emu avd snapshot list", timeout=15)
        return [TextContent(type="text", text=result.strip() or "(no snapshots)")]
    except Exception as exc:
        return [TextContent(type="text", text=f"Failed to list snapshots: {exc}")]


# ---- Emulator lifecycle ----

def handle_setup_emulator(args: dict) -> list:
    apk_path = args.get("apk_path", "").strip()
    steps = []
    # Route-aware (#29): a `serial` argument on this call aims setup at that
    # device without switching the process default.
    serial = dev.active_serial()

    # ── USB device path ──────────────────────────────────────────────
    if serial and not serial.startswith("emulator-"):
        try:
            device = dev.get_device()
        except dev.DeviceBusyError as exc:
            result = SetupEmulatorResult(
                ready=False, serial=serial, error=str(exc), lock=exc.lease,
            )
            return [TextContent(type="text", text=result.to_text())]
        except RuntimeError as exc:
            result = SetupEmulatorResult(
                ready=False, serial=serial, error=f"Cannot connect USB device: {exc}",
            )
            return [TextContent(type="text", text=result.to_text())]
        serial = device.serial
        steps.append("device_ready")

        # Keep screen on during session
        dev.extend_screen_timeout(device=device)
        steps.append("screen_timeout_extended")

        # Lower brightness to save power / reduce OLED burn-in
        dev.lower_brightness(device)
        steps.append("brightness_lowered")

        device_info = _fetch_device_info(device)
        steps.append("device_info")

        apk_installed = None
        if apk_path:
            if Path(apk_path).exists():
                try:
                    _silent_install(device, apk_path)
                    apk_installed = True
                    steps.append("apk_installed")
                except Exception as exc:
                    apk_installed = False
                    steps.append(f"apk_failed: {exc}")
                    dev.log("WARN", f"emulator setup: APK install failed: {exc}")
            else:
                apk_installed = False
                steps.append("apk_not_found")

        result = SetupEmulatorResult(
            ready=True, serial=serial, device=device_info,
            apk_installed=apk_installed, steps=steps,
        )
        return [TextContent(type="text", text=result.to_text())]

    # ── Emulator path (existing behavior) ────────────────────────────
    try:
        device = dev.get_device()
    except dev.DeviceBusyError as exc:
        result = SetupEmulatorResult(
            ready=False, serial=serial, error=str(exc), lock=exc.lease,
        )
        return [TextContent(type="text", text=result.to_text())]
    except RuntimeError as exc:
        result = SetupEmulatorResult(
            ready=False, serial=serial, error=f"Cannot start emulator: {exc}",
        )
        return [TextContent(type="text", text=result.to_text())]
    serial = device.serial
    steps.append("device_ready")

    device_info = _fetch_device_info(device)
    steps.append("device_info")

    apk_installed = None
    if apk_path:
        if Path(apk_path).exists():
            try:
                _silent_install(device, apk_path)
                apk_installed = True
                steps.append("apk_installed")
            except Exception as exc:
                apk_installed = False
                steps.append(f"apk_failed: {exc}")
                dev.log("WARN", f"emulator setup: APK install failed: {exc}")
        else:
            apk_installed = False
            steps.append("apk_not_found")

    lock = dev.lease_status(serial)
    result = SetupEmulatorResult(
        ready=True, serial=serial, session=config.EMULATOR_SESSION,
        device=device_info,
        lock=lock, apk_installed=apk_installed, steps=steps,
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_discover_wireless_adb(args: dict) -> list:
    """Scan a phone's IP for the current wireless debugging port and connect."""
    ip = args.get("ip", "").strip()
    if not ip:
        return [TextContent(type="text", text=to_json(
            {"status": "error", "message": "ip is required (e.g. '192.168.0.200')"}))]
    try:
        result = dev.discover_wireless_adb(
            ip,
            port_range=(int(args.get("port_start", 32768)), int(args.get("port_end", 61000))),
            timeout_per_port=float(args.get("timeout_per_port", 0.10)),
            try_mdns=bool(args.get("try_mdns", True)),
        )
        return [TextContent(type="text", text=to_json(result))]
    except Exception as exc:
        return [TextContent(type="text", text=to_json(
            {"status": "error", "host": ip, "message": f"{type(exc).__name__}: {exc}"}))]


def handle_list_devices(args: dict) -> list:
    all_devices = dev.list_all_devices()

    # Separate into categories
    online_usb = [d for d in all_devices if d["type"] == "usb" and d["state"] == "device"]
    online_emu = [d for d in all_devices if d["type"] == "emulator" and d["state"] == "device"]
    online_wifi = [d for d in all_devices if d["type"] == "wifi" and d["state"] == "device"]
    unauthorized = [d for d in all_devices if d["state"] == "unauthorized"]

    # Determine active serial — the CALLING SESSION's selection first (#31),
    # then the legacy process default (only meaningful when this session is
    # alone in the process), then a sensible online-device fallback.
    active_serial = session_scope.peek() or ""
    active_source = "session"
    if not active_serial and not session_scope.shared():
        active_serial = config.DEVICE_SERIAL or config.EMULATOR_SERIAL
        active_source = "process_default" if active_serial else ""
    if not active_serial:
        active_source = ""
    active_serial_valid = any(
        d["serial"] == active_serial and d["state"] == "device"
        for d in all_devices
    )
    if not active_serial or not active_serial_valid:
        if online_usb:
            active_serial = online_usb[0]["serial"]
        elif online_wifi:
            active_serial = online_wifi[0]["serial"]
        elif online_emu:
            active_serial = online_emu[0]["serial"]
        else:
            active_serial = all_devices[0]["serial"] if all_devices else ""

    # Enrich each entry with lease + active status
    for d in all_devices:
        d["active"] = d["serial"] == active_serial
        d["lease"] = dev.lease_status(d["serial"])
        d["queue"] = {
            "length": d["lease"]["queue_length"],
            "position": d["lease"]["queue_position"],
        }

    active_online = any(
        d["serial"] == active_serial and d["state"] == "device"
        for d in all_devices
    )

    # Hint: multiple devices → tell the AI it can choose explicitly
    online_count = len(online_usb) + len(online_wifi) + len(online_emu)
    shared = session_scope.shared()
    if config.PINNED_SERIAL:
        hint = (f"This server is pinned to {config.PINNED_SERIAL} "
                "(ANDROID_AUTOMATION_PIN_DEVICE); calls for other devices are refused.")
    elif online_count == 0:
        hint = ("No online devices found. Connect USB, run 'adb connect <ip>:<port>' "
                "for WiFi, or start an emulator with start_emulator.")
    elif online_count > 1 or shared:
        source = {
            "session": "this session's selection",
            "process_default": "the process default (no session selection yet)",
        }.get(active_source, "auto-detect")
        hint = (f"{online_count} devices online. Implicit target: {active_serial} "
                f"({source}). select_device(serial) changes THIS session's default "
                "only — other sessions sharing this server keep theirs. Pass serial "
                "on a call to target a device without switching anything.")
        if shared:
            hint += (f" {session_scope.session_count()} sessions attached: "
                     "install_apk(wipe_data/force_reinstall) and app(clear_data) "
                     "need an explicit serial.")
    else:
        hint = ""

    result = ListDevicesResult(
        active_serial=active_serial,
        session=config.EMULATOR_SESSION if active_serial.startswith("emulator-") else "",
        active_online=active_online,
        all_devices=all_devices,
        unauthorized_devices=unauthorized,
        lock=dev.lease_status(active_serial),
        hint=hint,
        active_source=active_source or ("auto_detect" if active_serial else ""),
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_select_device(args: dict) -> list:
    serial = args.get("serial", "").strip()
    if not serial:
        return [TextContent(type="text", text=to_json(
            {"code": "MISSING_REQUIRED_ARG", "message": "serial is required. "
             "Use list_devices to see available devices.",
             "remediation": "Provide the serial argument from list_devices output.",
             "context": {"arg_name": "serial"}}))]

    # A pinned process cannot switch — its whole point is that concurrent
    # instances never steal each other's device.
    if config.PINNED_SERIAL and serial != config.PINNED_SERIAL:
        return [TextContent(type="text", text=to_json({
            "code": "PINNED_MISMATCH",
            "message": f"This MCP server is pinned to '{config.PINNED_SERIAL}' "
                       "(ANDROID_AUTOMATION_PIN_DEVICE) and cannot switch devices. "
                       f"Run a separate MCP instance for '{serial}' (its own "
                       "ANDROID_SERIAL + ANDROID_AUTOMATION_PIN_DEVICE) and call "
                       "its tools instead.",
            "remediation": "Run a separate MCP instance per device with ANDROID_AUTOMATION_PIN_DEVICE set",
            "context": {"pinned": config.PINNED_SERIAL, "requested": serial},
        }))]

    # Only sessions with a session ID (in _meta) can have a persistent selection.
    # Unidentified callers must use serial= on every call.
    session_key = session_scope.current_key()
    if session_key is None:
        return [TextContent(type="text", text=to_json({
            "code": "SESSION_REQUIRED",
            "message": "select_device() requires a client that sends a session ID "
                       "in the request _meta (e.g., 'mcp/sessionId'). "
                       "Your client does not send a session ID, so it cannot have "
                       "a persistent device selection. Instead, pass serial='<adb serial>' "
                       "on each tool call, or set ANDROID_SERIAL environment variable "
                       "when starting the MCP server.",
            "remediation": "Use a session-aware client (OpenCode), pass serial= on each tool call, or set ANDROID_SERIAL",
            "context": {},
        }))]

    # Get this session's previous selection (not the process default)
    previous = session_scope.selection_for(session_key)

    # Make sure the device is (or can be) in the ADB list
    known = {d["serial"] for d in dev.list_all_devices()}
    if serial not in known:
        if dev._is_tcp_serial(serial):
            dev.log("INFO", f"WiFi device {serial} not in ADB list — attempting adb connect...")
            try:
                dev.get_client().connect(serial)
                time.sleep(1)
            except Exception as exc:
                return [TextContent(type="text", text=to_json(
                    {"status": "error", "serial": serial, "message": f"adb connect failed: {exc}"}))]
            known = {d["serial"] for d in dev.list_all_devices()}
        if serial not in known:
            return [TextContent(type="text", text=to_json(
                {"status": "not_found", "serial": serial,
                 "message": "Device not in ADB list. Check USB/WiFi connection."}))]

    # Release the lease this session held on its previous device
    if previous and previous != serial:
        dev.release_lease(previous)

    # Acquire the per-device lease (blocks up to DEVICE_QUEUE_WAIT_SECONDS)
    lease = dev.acquire_lease(serial, wait=True)
    if not lease.get("acquired"):
        return [TextContent(type="text", text=to_json({
            "status": "busy", "serial": serial,
            "queue_position": lease.get("queue_position"),
            "holder_pid": lease.get("holder_pid"),
            "holder_idle_seconds": lease.get("holder_idle_seconds"),
            "waited_seconds": lease.get("waited_seconds"),
            "message": f"Device {serial} is busy (held by PID {lease.get('holder_pid')}). "
                       f"Queue position {lease.get('queue_position')}. "
                       "Retry later, or select a different device.",
        }))]

    try:
        device = dev.ensure_device(serial, set_default=False)
    except Exception as exc:
        dev.release_lease(serial)
        return [TextContent(type="text", text=to_json(
            {"status": "error", "serial": serial, "message": str(exc)}))]

    session_scope.remember(serial)

    info = _fetch_device_info(device)
    attached = session_scope.session_count()
    if attached > 1:
        message = (
            f"Device {serial} is now THIS session's default: calls from this "
            f"session without a serial argument target it. {attached} "
            "sessions are attached to this server — their selections are unchanged "
            "(pass serial on a call to target a device without switching)."
        )
    else:
        message = (
            f"Device {serial} is now this session's default: calls WITHOUT a "
            "serial argument target it. Other sessions sharing this server keep "
            "their own selections; pass serial to target a device without "
            "switching."
        )
    result = SelectDeviceResult(
        status="acquired",
        serial=serial,
        device_type=dev.device_type(serial),
        device=info,
        lease=dev.lease_status(serial),
        message=message,
    )
    return [TextContent(type="text", text=result.to_text())]

def _use_http_emulator() -> bool:
    """The HTTP helper service is used only when EMULATOR_API_URL is set."""
    return bool(config.EMULATOR_API_URL)


def _start_failed(reason: str) -> list:
    return [TextContent(type="text", text=to_json(
        {"status": "failed", "reason": f"Failed to start emulator: {reason}"}))]


def _start_local(args: dict, wait: float) -> list:
    try:
        avd = emu_local.choose_avd(str(args.get("avd") or ""))
        info = emu_local.start(avd, timeout=wait)
    except emu_local.EmulatorError as exc:
        return _start_failed(str(exc))
    if info.get("serial"):
        config.EMULATOR_SERIAL = info["serial"]
    return [TextContent(type="text", text=to_json(info))]


def _http_start_problem(info: Any) -> str:
    """Why the HTTP service's /start answer is unusable, or "" when it is fine."""
    if not isinstance(info, dict) or not info.get("serial"):
        return "the emulator service returned no serial"
    if str(info.get("status", "")).lower() == "dead" or ("pid" in info and not info["pid"]):
        return "the emulator service session is dead (no running emulator process)"
    return ""


def handle_start_emulator(args: dict) -> list:
    """Boot an emulator without ever blocking past EMULATOR_START_DEADLINE (#2).

    Result `status`: booted, booting (still coming up; confirm with
    list_devices) or failed (with `reason`).
    """
    wait = max(1, min(config.BOOT_TIMEOUT, config.START_DEADLINE))
    if not _use_http_emulator():
        return _start_local(args, wait)
    deadline = time.monotonic() + wait
    try:
        info = dev.api_start(config.EMULATOR_SESSION, timeout=wait)
        problem = _http_start_problem(info)
    except RuntimeError as exc:
        problem = str(exc)
    if problem:
        if emu_local.find_emulator_binary():
            # The service cannot boot it; the local SDK can.
            return _start_local(args, max(1, deadline - time.monotonic()))
        return _start_failed(f"{problem}. Unset EMULATOR_API_URL to use the local "
                             "Android SDK emulator, or fix the service.")
    config.EMULATOR_SERIAL = info["serial"]
    serial = info["serial"]
    result = {"serial": serial, "port": info.get("port")}
    try:
        dev.wait_for_device(dev.get_client(), serial,
                            timeout=max(1, deadline - time.monotonic()))
    except RuntimeError:
        return [TextContent(type="text", text=to_json({
            "status": "booting", **result,
            "message": f"{serial} was still booting after {wait:g}s. Confirm with list_devices."}))]
    return [TextContent(type="text", text=to_json({"status": "booted", **result}))]


def handle_stop_emulator(args: dict) -> list:
    serial = str(args.get("serial") or "").strip() or dev.active_serial()
    if _use_http_emulator():
        try:
            info = dev.api_stop(config.EMULATOR_SESSION)
        except RuntimeError as exc:
            return [TextContent(type="text", text=f"Failed to stop emulator: {exc}")]
    else:
        try:
            info = emu_local.stop(serial)
        except emu_local.EmulatorError as exc:
            return [TextContent(type="text", text=f"Failed to stop emulator: {exc}")]
    dev.reset_device_cache(serial)
    os.environ["EMULATOR_SERIAL"] = ""
    config.EMULATOR_SERIAL = ""
    if serial and serial.startswith("emulator-"):
        # The session's own default points at a now-dead serial (#31).
        session_scope.remember("")
    if serial:
        dev.release_lease(serial, unconditionally=True)
    return [TextContent(type="text", text=to_json(info))]


def handle_list_emulators(args: dict) -> list:
    if _use_http_emulator():
        try:
            return [TextContent(type="text", text=to_json({"backend": "http", "emulators": dev.api_list()}))]
        except RuntimeError as exc:
            return [TextContent(type="text", text=f"Failed to list emulators: {exc}")]
    try:
        avds = emu_local.list_avds()
    except emu_local.EmulatorError as exc:
        return [TextContent(type="text", text=f"Failed to list emulators: {exc}")]
    return [TextContent(type="text", text=to_json({"backend": "local", "avds": avds,
                                                   "default_avd": config.EMULATOR_AVD or None}))]


def handle_unlock_emulator(args: dict) -> list:
    serial = dev.active_serial()
    if not serial:
        # Same target rules as every other tool: explicit route, session
        # selection, configured default, then single-device auto-detect (#57).
        try:
            serial = dev.resolve_target_serial()
        except RuntimeError as exc:
            return [TextContent(type="text", text=str(exc))]
    before = dev.lease_status(serial)
    dev.release_lease(serial, unconditionally=True)
    after = dev.lease_status(serial)
    result = UnlockResult(
        was_locked=before.get("leased", False),
        previous_holder_pid=before.get("holder_pid"),
        now_locked=after.get("leased", False),
    )
    return [TextContent(type="text", text=result.to_text())]


# ---- IME ----

def handle_dismiss_system_dialogs(args: dict) -> list:
    dev.dismiss_system_dialogs()
    return [TextContent(type="text", text="System dialogs dismissed (CLOSE_SYSTEM_DIALOGS broadcast + BACK key)")]


def handle_disable_animations(args: dict) -> list:
    dev.disable_animations()
    return [TextContent(type="text", text="All animations disabled (window, transition, animator)")]


# ---- App lifecycle ----

def launch_package(pkg: str, stop_first: bool = False, clear_data: bool = False) -> dict:
    """Launch a package's launcher activity and wait until it is up.

    Shared by the `app` tool and the flow `launch` step. ``stop_first``
    force-stops the app first; ``clear_data`` wipes its data (`pm clear`, guarded
    like `app clear_data`). Returns {status, package, component?, ...}; status is
    ``no_launcher`` when the package has no launcher activity.
    """
    device = dev.get_device()
    if clear_data:
        dev.require_explicit_device("launch clear_data")
        device.shell(f"pm clear {pkg}", timeout=config.SHELL_TIMEOUT_NORMAL)
    elif stop_first:
        device.shell(f"am force-stop {pkg}", timeout=config.SHELL_TIMEOUT_NORMAL)
    result = device.shell(
        f"cmd package resolve-activity --brief {pkg}", timeout=config.SHELL_TIMEOUT_NORMAL,
    ).strip()
    if not result or "No activities found" in result:
        return {"status": "no_launcher", "package": pkg}
    component = _parse_resolve_activity(result)
    if not component:
        return {"status": "no_launcher", "package": pkg}
    supervised = dev.launch_and_supervise(component, package_hint=pkg)
    return {"package": pkg, "component": component, **supervised}


def handle_launch_package(args: dict) -> list:
    pkg = args["package_name"]
    result = launch_package(pkg)
    if result["status"] == "no_launcher":
        return [TextContent(type="text", text=f"No launcher activity found for {pkg}")]
    return [TextContent(type="text", text=to_json(result))]


def handle_force_stop_app(args: dict) -> list:
    pkg = args["package_name"]
    dev.get_device().shell(f"am force-stop {pkg}", timeout=config.SHELL_TIMEOUT_NORMAL)
    return [TextContent(type="text", text=f"Force-stopped: {pkg}")]


def handle_clear_text(args: dict) -> list:
    dev.clear_focused_edittext()
    return [TextContent(type="text", text="Field cleared. Ready for input_text.")]


def handle_clear_app_data(args: dict) -> list:
    pkg = args["package_name"]
    # Defense in depth (#31): `pm clear` is irreversible, so an implicit
    # device is only acceptable while this session is alone in the process.
    dev.require_explicit_device("app clear_data")
    result = dev.get_device().shell(f"pm clear {pkg}", timeout=config.SHELL_TIMEOUT_NORMAL).strip()
    result_obj = ClearAppDataResult(package=pkg, result=result)
    return [TextContent(type="text", text=result_obj.to_text())]


# ---- Compose PIN entry ----

def handle_input_pin(args: dict) -> list:
    pin = args["pin"]
    if not pin.isdigit():
        return [TextContent(type="text", text=f"PIN must be digits only, got: {pin}")]

    device = dev.get_device()
    digit_positions: dict[str, tuple[int, int]] = {}
    try:
        xml_str = vt.get_view_xml()
        root = ET.fromstring(xml_str)
        for el in root.iter():
            el_text = el.get("text", "").strip()
            if el_text in ("0", "1", "2", "3", "4", "5", "6", "7", "8", "9"):
                bounds = el.get("bounds", "")
                if bounds:
                    cx, cy = vt.parse_bounds(bounds)
                    digit_positions[el_text] = (cx, cy)
    except Exception:
        pass

    if not digit_positions:
        return [TextContent(type="text", text=to_json({
            "error": "No numpad found in view tree. This field uses a "
                     "system keyboard, not a custom Compose numpad.",
            "action": "Use input_text to type the value, then "
                      "press_key ENTER or tap the confirm button.",
        }))]

    results = []
    for digit in pin:
        if digit not in digit_positions:
            results.append(f"\u2717 Unknown digit: {digit}")
            continue
        x, y = digit_positions[digit]
        try:
            dev.get_device().shell(f"input tap {x} {y}", timeout=config.SHELL_TIMEOUT_NORMAL)
            results.append(f"\u2713 {digit} at ({x},{y})")
        except Exception as exc:
            results.append(f"\u2717 {digit}: {exc}")
        time.sleep(0.15)

    source = "view-tree" if len(digit_positions) > 5 else "grid-calc"
    return [TextContent(type="text", text=f"PIN entry complete ({pin}) [{source}]:\n" + "\n".join(results))]


# ---- Raw ADB ----

def handle_run_as_sqlite3(args: dict) -> list:
    package_name = args["package_name"]
    database = args["database"]
    query = args["query"]
    timeout = min(args.get("timeout", 15), 60)

    device = dev.get_device()

    # Normalize database path: if it doesn't start with / and doesn't start with databases/
    if not database.startswith("/") and not database.startswith("databases/"):
        database = f"databases/{database}"

    # Step 1: Check if the package exists and is debuggable
    check_pkg = device.shell(f"run-as {package_name} id", timeout=timeout).strip()
    if "unknown package" in check_pkg or "not debuggable" in check_pkg or check_pkg.startswith("run-as:"):
        result = SqliteQueryResult(
            package_name=package_name,
            database=database,
            query=query,
            error=f"Error checking package: {check_pkg}",
        )
        return [TextContent(type="text", text=result.to_text())]

    # Step 2: Check if database file exists
    check_db = device.shell(f"run-as {package_name} ls {database}", timeout=timeout).strip()
    if "No such file or directory" in check_db:
        result = SqliteQueryResult(
            package_name=package_name,
            database=database,
            query=query,
            error=f"Database file '{database}' not found for package '{package_name}'.",
        )
        return [TextContent(type="text", text=result.to_text())]

    # Step 3: Run sqlite3 query
    escaped_query = query.replace("'", "'\\''")
    command = f"run-as {package_name} sqlite3 {database} '{escaped_query}'"
    output = device.shell(command, timeout=timeout).strip()

    # Check for sqlite3 binary missing
    if "sqlite3: not found" in output:
        result = SqliteQueryResult(
            package_name=package_name,
            database=database,
            query=query,
            error="sqlite3 command is not available on this device's run-as shell.",
        )
        return [TextContent(type="text", text=result.to_text())]

    result = SqliteQueryResult(
        package_name=package_name,
        database=database,
        query=query,
        output=output if output else "(empty)",
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_adb_shell(args: dict) -> list:
    command = args["command"]
    reason = args.get("reason", "(no reason provided)")
    timeout = min(args.get("timeout", 15), 60)
    output = dev.get_device().shell(command, timeout=timeout)
    result = AdbShellResult(
        command=command,
        reason=reason,
        output=output.strip() if output else "(empty)",
        warning=(
            "\u26a0\ufe0f Raw ADB used. If this functionality is needed regularly, "
            "it should be added as a dedicated MCP tool. "
            f"Reason given: {reason}"
        ),
    )
    return [TextContent(type="text", text=result.to_text())]


def handle_act(args: dict) -> list:
    """Run an inline step list through the flow engine — one call, one payload.

    A scripted sequence (add 3 items, set the quantity, assert the total) is
    N round trips and N payloads when driven one tool at a time. Here it is one
    call whose report is a line per step.

    Failure is never hidden: each step reports ok/failed, steps after a failure
    are reported `skipped`, and `stop_on_failure=false` records the failure and
    continues. A missing label fails at once (no derived fallbacks, except the
    short `assert` retry) unless the step sets `self_heal: true`; a failure
    returns the screen. `step_timeout_s` clamps `wait`/`wait_until` so a condition that
    never comes true cannot burn the whole MCP timeout.
    """
    from .flows import run_flow
    from .flows.inline import fail_fast, steps_to_flow
    from . import analysis as _analysis

    raw_steps = args.get("steps") or []
    if not isinstance(raw_steps, list) or not raw_steps:
        return [TextContent(type="text", text=to_json({
            "status": "error",
            "message": "steps must be a non-empty list",
            "example": [{"tap_text": "Coca cola"},
                        {"set_text": {"label": "Qty", "value": "2"}}],
        }))]

    step_timeout = float(args.get("step_timeout_s", 10) or 10)
    stop_on_failure = args.get("stop_on_failure", True)
    screen_mode = str(args.get("return_screen") or "summary").lower()

    # Clamp the only actions that can wait indefinitely; the rest are bounded by
    # the adb shell timeouts inside the flow actions.
    steps = []
    for step in raw_steps:
        if not isinstance(step, dict):
            steps.append(step)
            continue
        step = dict(step)
        if "wait" in step:
            cfg = step["wait"]
            secs = cfg if isinstance(cfg, (int, float)) else (
                cfg.get("seconds") if isinstance(cfg, dict) else None)
            if secs is not None and float(secs) > step_timeout:
                step["wait"] = {"seconds": step_timeout}
        if "wait_until" in step and isinstance(step["wait_until"], dict):
            cfg = dict(step["wait_until"])
            if float(cfg.get("timeout_s", 15)) > step_timeout:
                cfg["timeout_s"] = step_timeout
            step["wait_until"] = cfg
        if "assert_log" in step:
            cfg = step["assert_log"]
            cfg = dict(cfg) if isinstance(cfg, dict) else {"pattern": cfg}
            if float(cfg.get("timeout_s", 10)) > step_timeout:
                cfg["timeout_s"] = step_timeout
            step["assert_log"] = cfg
        if not stop_on_failure:
            step["optional"] = True
        steps.append(step)

    flow, errors = steps_to_flow(steps)
    if errors:
        return [TextContent(type="text", text=to_json({
            "status": "invalid_steps", "errors": errors[:5],
            "error_count": len(errors)}))]

    flow.steps = fail_fast(flow.steps)
    started = time.time()
    result = run_flow(flow)
    elapsed = round(time.time() - started, 2)

    report_steps = []
    for outcome in result.steps:
        entry = {
            "index": outcome.index,
            "type": outcome.step_type,
            "ok": outcome.status == "passed",
        }
        if outcome.name:
            entry["name"] = outcome.name
        if outcome.detail:
            entry["detail"] = outcome.detail[:80]
        if not entry["ok"]:
            entry["status"] = outcome.status
        report_steps.append(entry)

    # Steps the engine never reached
    for i in range(len(report_steps), len(steps)):
        report_steps.append({"index": i, "ok": False, "status": "skipped"})

    failed = [e for e in report_steps if not e["ok"] and e.get("status") != "skipped"]
    payload: dict = {
        "status": ("failed" if failed else
                   "passed_after_recovery" if result.status == "passed_after_recovery"
                   else "passed"),
        "steps": report_steps,
        "elapsed_s": elapsed,
    }
    if result.status == "passed_after_recovery" and not failed:
        payload["recovered"] = True
        if result.self_healed_steps:
            payload["self_healed_steps"] = result.self_healed_steps
    if failed:
        payload["failed"] = [e["index"] for e in failed]
        payload["hint"] = "failed step reported above; inspect it, then retry the batch"
    if result.error:
        payload["error"] = str(result.error)[:200]

    # A failure carries the screen even with "none", so the caller can correct
    # itself in one call. Not when the device is lost (status "error").
    if screen_mode != "none" or (failed and result.status != "error"):
        try:
            tree = result.failure_tree  # None: the screen may have changed, dump
            if screen_mode == "tree":
                payload["screen"] = vt.xml_to_markdown(tree or vt.get_view_xml())
            else:
                payload["screen"] = _analysis.describe_screen(tree)
        except Exception as exc:
            payload["screen_error"] = str(exc)[:120]

    return [TextContent(type="text", text=to_json(payload))]


# ---- Consolidated surfaces (schema diet, #2) -------------------------------
# These are the public tools; the individual handlers below stay registered so
# old callers (and saved flows/tests) keep working. Only the *schema* shrinks.

def _action_error(tool: str, action: str, actions: dict) -> list:
    return [TextContent(type="text", text=to_json({
        "status": "error",
        "message": f"unknown action '{action}' for {tool}",
        "actions": sorted(actions),
    }))]


def handle_device_power(args: dict) -> list:
    """wake / sleep / shutdown / status / screen timeout / brightness."""
    table = {
        "wake": handle_wake_device,
        "sleep": handle_sleep_device,
        "shutdown": handle_shutdown_device,
        "status": handle_device_status,
        "keep_awake": handle_keep_screen_on,
        "restore_timeout": handle_restore_screen_timeout,
        "dim": handle_lower_brightness,
        "restore_brightness": handle_restore_brightness,
    }
    action = (args.get("action") or "").strip().lower()
    fn = table.get(action)
    if fn is None:
        return _action_error("device_power", action, table)
    return fn(args)


def handle_emulator(args: dict) -> list:
    """Emulator/system lifecycle: setup, start, stop, dismiss dialogs, animations."""
    table = {
        "setup": handle_setup_emulator,
        "start": handle_start_emulator,
        "stop": handle_stop_emulator,
        "list": handle_list_emulators,
        "dismiss_dialogs": handle_dismiss_system_dialogs,
        "disable_animations": handle_disable_animations,
    }
    action = (args.get("action") or "setup").strip().lower()
    fn = table.get(action)
    if fn is None:
        return _action_error("emulator", action, table)
    return fn(args)


def handle_annotate(args: dict) -> list:
    """toast / box / arrow / list — one tool instead of five."""
    if args.get("kind"):
        kind = str(args["kind"]).strip().lower()
    elif args.get("from_x") is not None:
        kind = "arrow"
    elif args.get("x1") is not None:
        kind = "box"
    else:
        kind = "toast"
    table = {
        "toast": handle_annotate_toast,
        "text": handle_annotate_toast,
        "box": handle_annotate_box,
        "arrow": handle_annotate_arrow,
        "list": handle_get_annotations,
    }
    fn = table.get(kind)
    if fn is None:
        return _action_error("annotate", kind, table)
    return fn(args)


def handle_app(args: dict) -> list:
    """launch / stop / clear_data for an installed package."""
    table = {
        "launch": handle_launch_package,
        "stop": handle_force_stop_app,
        "clear_data": handle_clear_app_data,
    }
    action = (args.get("action") or "").strip().lower()
    fn = table.get(action)
    if fn is None:
        return _action_error("app", action, table)
    return fn(args)


# ---- Flow engine (Phase 3) ----


def _resume_args(args: dict) -> tuple:
    """(resume_from, run_id) from explicit args and/or a recovery_context.

    Only the server-generated ``run_id`` is trusted for resuming; everything
    else the client sends back is informational. A resume without a valid
    run_id fails (recovery.unknown_run_message).
    """
    resume_from = args.get("resume_from")
    rc = args.get("recovery_context")
    run_id = args.get("run_id")
    if isinstance(rc, dict):
        if resume_from is None:
            resume_from = rc.get("failed_step_index")
            if resume_from is None:
                resume_from = rc.get("resume_from")
        run_id = run_id or rc.get("run_id")
    return resume_from, run_id


def _load_flow_or_invalid(target: str):
    """Load + validate a flow once. Returns (flow, None) or (None, invalid_flow payload).

    Loading validates (parse_flow raises on any problem), so the handler's
    single load is the one validation pass for the run.
    """
    from .flows import load_flow
    try:
        return load_flow(target), None
    except (FileNotFoundError, ValueError) as exc:
        return None, [TextContent(type="text", text=to_json({
            "status": "invalid_flow", "ok": False, "flow": target,
            "error": str(exc), "errors": []}))]


# Step fields that say nothing when empty.
_EMPTY_STEP_FIELDS = ("name", "captures", "children", "fallbacks_tried")


def _compact_steps(steps: list) -> list:
    out = []
    for step in steps:
        step = {k: v for k, v in step.items() if v or k not in _EMPTY_STEP_FIELDS}
        if "children" in step:
            step["children"] = _compact_steps(step["children"])
        out.append(step)
    return out


def _compact_flow_report(report: dict) -> dict:
    """Drop empty step fields and, on a paused run, repeated recovery data.

    ``prior_attempts`` already lists the fallbacks tried, and an ``element`` built
    from the failed label repeats ``failed_label``. Nothing here is read back on
    resume (only ``run_id`` and ``failed_step_index`` are).
    """
    report["steps"] = _compact_steps(report.get("steps") or [])
    rc = report.get("recovery_context")
    if report.get("status") != "needs_recovery" or not rc:
        return report
    rc = dict(rc)
    label = rc.get("failed_label")
    if rc.get("element") == {"label": label, "search_type": "text", "search_value": label}:
        del rc["element"]
    tried = rc.get("fallbacks_tried")
    if rc.get("prior_attempts") == [{"kind": "fallback", "result": t} for t in tried or []]:
        rc.pop("fallbacks_tried", None)
        for step in report["steps"]:
            if step.get("fallbacks_tried") == tried:
                del step["fallbacks_tried"]
    report["recovery_context"] = rc
    return report


def handle_run_flow(args: dict) -> list:
    from .flows import run_flow
    target = args.get("path_or_name") or args.get("flow") or ""
    if not target:
        return [TextContent(type="text", text=to_json({"status": "error", "ok": False, "message": "path_or_name is required"}))]
    inputs = args.get("inputs") or {}
    artifacts_dir = args.get("artifacts_dir") or ""
    resume_from, run_id = _resume_args(args)
    recovery_action = args.get("recovery_action")
    test_patch = args.get("test_patch")

    flow, invalid = _load_flow_or_invalid(target)
    if invalid is not None:
        return invalid

    try:
        # Return-control (needs_recovery) is opt-in: plain run_flow reports
        # failed/error. Resuming a recovery (resume_from) or recovery=true asks for it.
        # The run's device lease is released when it ends (pass, fail, error or
        # exception); a lease this session already held stays held.
        with dev.run_lease_scope():
            result = run_flow(flow, inputs=inputs, artifacts_dir=artifacts_dir or None,
                              resume_from=resume_from, recovery_action=recovery_action,
                              test_patch=test_patch, run_id=run_id,
                              max_iterations=args.get("max_iterations"),
                              recovery=bool(args.get("recovery")) or resume_from is not None or bool(run_id),
                              validated=True)
        report = result.to_dict()
        if report.get("status") == "needs_recovery":
            report = _compact_flow_report(report)
        return [TextContent(type="text", text=to_json(report))]
    except Exception as exc:
        return [TextContent(type="text", text=to_json({
            "status": "error", "ok": False, "flow": target, "error": f"{type(exc).__name__}: {exc}"}))]


def handle_list_flows(args: dict) -> list:
    from .flows.library import flow_index
    folder = args.get("dir") or ""
    if folder:
        path = Path(str(folder)).expanduser()
        if not path.exists():
            return [TextContent(type="text", text=to_json({"status": "error", "ok": False, "message": f"dir does not exist: {folder}"}))]
        if not path.is_dir():
            return [TextContent(type="text", text=to_json({"status": "error", "ok": False, "message": f"dir is not a directory: {folder}"}))]
        flows, duplicates = flow_index(path)
    else:
        flows, duplicates = flow_index()
    payload = {"status": "ok", "total": len(flows), "flows": flows}
    if duplicates:
        # Two files with one flow name: a `use` by that name fails until one is renamed.
        payload["duplicates"] = [{"name": n, "paths": p} for n, p in duplicates.items()]
    return [TextContent(type="text", text=to_json(payload))]


def handle_validate_flow(args: dict) -> list:
    from .flows import validate_flow_file
    target = args.get("path") or args.get("flow") or ""
    if not target:
        return [TextContent(type="text", text=to_json({"status": "error", "message": "path is required"}))]
    return [TextContent(type="text", text=to_json(validate_flow_file(target)))]


def handle_new_flow(args: dict) -> list:
    from .flows import new_flow
    name = args.get("name", "").strip()
    goal = args.get("goal", "")
    out_dir = args.get("out_dir") or None
    if not name:
        return [TextContent(type="text", text=to_json({"status": "error", "message": "name is required"}))]
    try:
        result = new_flow(name, goal, out_dir)
        return [TextContent(type="text", text=to_json({"status": "ok", **result}))]
    except (ValueError, FileExistsError) as exc:
        return [TextContent(type="text", text=to_json({"status": "error", "message": str(exc)}))]


def handle_run_flow_with_recovery(args: dict) -> list:
    """Run a flow with AI-in-the-loop recovery.

    When a step fails the result has status ``needs_recovery`` and a
    ``recovery_context``. Call again with that ``recovery_context`` (unchanged)
    plus an optional ``recovery_action`` and/or ``test_patch``; the run
    resumes at the failed step with the variables captured so far.

    Patches (``test_patch``) apply to the in-memory flow for this run only;
    the flow file is never written. The iteration cap is enforced by the
    server per run (``recovery_context.run_id``), not by client counters.

    Args:
        path_or_name: Flow name or path
        inputs: Flow input variables
        artifacts_dir: Directory for screenshots/artifacts
        recovery_context: recovery_context from the previous needs_recovery result
        recovery_action: {action: "tap|scroll_to|set_text|press_key|tap_any|swipe|wait|skip", params: {...}}
        test_patch: List of patch ops (replace_step, update_step, insert_step, remove_step, skip_step)
        max_iterations: Max recovery resumes (default 5, hard max 10)

    Returns:
        FlowResult with status: passed|passed_after_recovery|failed|error|needs_recovery
    """
    from .flows import run_flow

    target = args.get("path_or_name") or args.get("flow") or ""
    if not target:
        return [TextContent(type="text", text=to_json({"status": "error", "ok": False, "message": "path_or_name is required"}))]

    inputs = args.get("inputs") or {}
    artifacts_dir = args.get("artifacts_dir") or ""
    max_iterations = args.get("max_iterations", 5)
    recovery_action = args.get("recovery_action")
    test_patch = args.get("test_patch")
    resume_from, run_id = _resume_args(args)

    flow, invalid = _load_flow_or_invalid(target)
    if invalid is not None:
        return invalid

    try:
        with dev.run_lease_scope():
            result = run_flow(flow, inputs=inputs, artifacts_dir=artifacts_dir or None,
                              resume_from=resume_from, recovery_action=recovery_action,
                              test_patch=test_patch, recovery=True,
                              run_id=run_id, max_iterations=max_iterations,
                              validated=True)
        report = _compact_flow_report(result.to_dict())

        if report.get("status") == "needs_recovery":
            rc = report.get("recovery_context") or {}
            scope_note = (" The failure is inside a block (use/if/repeat/retry): resuming re-runs the whole block."
                          if rc.get("resume_scope") == "block" else "")
            report["_recovery_guidance"] = {
                "message": ("Flow needs recovery. Call run_flow_with_recovery again with this "
                            "result's recovery_context (unchanged) plus recovery_action and/or "
                            "test_patch. Patches apply to this run only; the flow file is not "
                            "modified." + scope_note),
                "next_call_args": {
                    "path_or_name": target,
                    "inputs": inputs,
                    "artifacts_dir": artifacts_dir,
                    "max_iterations": max_iterations,
                    "recovery_context": "<this result's recovery_context>",
                },
            }

        return [TextContent(type="text", text=to_json(report))]
    except Exception as exc:
        return [TextContent(type="text", text=to_json({
            "status": "error", "ok": False, "flow": target, "error": f"{type(exc).__name__}: {exc}"}))]


# ---- USB Device Management ----

def handle_wake_device(args: dict) -> list:
    result = dev.wake_device()
    return [TextContent(type="text", text=to_json(result))]


def handle_sleep_device(args: dict) -> list:
    result = dev.sleep_device()
    return [TextContent(type="text", text=to_json(result))]


def handle_shutdown_device(args: dict) -> list:
    result = dev.shutdown_device()
    return [TextContent(type="text", text=to_json(result))]


def handle_device_status(args: dict) -> list:
    result = dev.device_status()
    # Payload accounting: how much context this session has spent on tool
    # results so far. Cheap to include here and otherwise invisible.
    from . import payload as _payload
    stats = _payload.stats()
    if stats.calls:
        result["payload"] = {
            "calls": stats.calls,
            "total_bytes": stats.bytes,
            "truncated_calls": stats.truncated,
            "top": stats.summary(top=3)["top"],
        }
    return [TextContent(type="text", text=to_json(result))]


def handle_keep_screen_on(args: dict) -> list:
    seconds = args.get("timeout_seconds", config.SCREEN_ON_TIMEOUT_SECONDS)
    dev.extend_screen_timeout(seconds)
    return [TextContent(type="text", text=to_json({
        "action": "extended", "timeout_seconds": seconds,
    }))]


def handle_restore_screen_timeout(args: dict) -> list:
    # The call's own device (route/default), not every device we touched.
    dev.restore_screen_timeout(dev.get_device())
    return [TextContent(type="text", text=to_json({"action": "restored"}))]


def handle_lower_brightness(args: dict) -> list:
    dev.lower_brightness()
    return [TextContent(type="text", text=to_json({"action": "lowered", "brightness": config.SCREEN_BRIGHTNESS_MIN}))]


def handle_restore_brightness(args: dict) -> list:
    # The call's own device (route/default), not every device we touched.
    dev.restore_brightness(dev.get_device())
    return [TextContent(type="text", text=to_json({"action": "restored"}))]


# ---- Logcat Search ----

def _resolve_pid(device, package: str) -> str | None:
    """Resolve a package name to its PID. Returns None if not running."""
    # Try pidof first (most reliable, available on modern Android)
    try:
        pid = device.shell(f"pidof {package}", timeout=5).strip()
        if pid and pid.isdigit():
            return pid
        # pidof might return multiple PIDs, take the first
        if pid:
            parts = pid.split()
            if parts and parts[0].isdigit():
                return parts[0]
    except Exception:
        pass

    # Fallback: parse ps output
    try:
        ps_out = device.shell(f"ps -A 2>/dev/null | grep {package}", timeout=5).strip()
        if ps_out:
            # ps -A output: USER PID PPID VSZ RSS WCHAN ADDR S NAME
            # Look for lines ending with the package name
            for line in ps_out.split("\n"):
                parts = line.strip().split()
                if len(parts) >= 2 and package in line:
                    # PID is typically the second column
                    for p in parts:
                        if p.isdigit() and len(p) >= 2:
                            return p
    except Exception:
        pass

    return None


def handle_search_logcat(args: dict) -> list:
    """Capture and filter logcat output.

    Filters: package (via PID), log level, tag substring, keyword in message.
    Designed for AI analysis — returns structured, readable output.
    """
    package = args.get("package", "").strip()
    level = args.get("level", "").strip().upper()
    tag = args.get("tag", "").strip()
    keyword = args.get("keyword", "").strip()
    max_lines = min(args.get("lines", 50), 2000)
    clear_first = args.get("clear_first", False)
    timeout_seconds = min(args.get("timeout_seconds", 5), 30)

    device = dev.get_device()
    filters = []
    logcat_args = ["-d"]  # dump and exit
    meta = {}

    # Resolve package to PID
    pid = None
    if package:
        pid = _resolve_pid(device, package)
        meta["package"] = package
        meta["pid"] = pid
        if pid:
            logcat_args.extend(["--pid", pid])
        else:
            return [TextContent(type="text", text=to_json({
                "error": f"Package '{package}' is not running. Start the app first.",
                "hint": "Use launch_package to start the app, then retry.",
            }))]

    # Log level filter
    if level and level in "VDIWEF":
        logcat_args.append(f"*:{level}")
        meta["level"] = level
    else:
        meta["level"] = "all"

    # Tag filter: use logcat's native tag:level format
    if tag:
        logcat_args.append(f"{tag}:{'D' if not level else level}")
        meta["tag_filter"] = tag

    # Build format: threadtime for precise timestamps
    logcat_args.extend(["-v", "threadtime"])

    # Clear buffer if requested
    if clear_first:
        try:
            device.shell("logcat -c", timeout=5)
            meta["buffer_cleared"] = True
        except Exception as exc:
            meta["buffer_cleared"] = False
            meta["clear_error"] = str(exc)

    # If clearing and waiting, sleep first then dump
    if clear_first and timeout_seconds > 0:
        time.sleep(timeout_seconds)
        meta["capture_duration_seconds"] = timeout_seconds

    # Build and run the command
    cmd_parts = ["logcat"] + logcat_args
    cmd_str = " ".join(cmd_parts)
    meta["command"] = cmd_str

    try:
        raw = device.shell(cmd_str, timeout=max(15, timeout_seconds + 5))
    except Exception as exc:
        return [TextContent(type="text", text=to_json({
            "error": f"logcat failed: {exc}",
            "command": cmd_str,
        }))]

    # Post-filter: keyword search in message body
    lines = raw.strip().split("\n") if raw.strip() else []
    if keyword:
        kw_lower = keyword.lower()
        lines = [l for l in lines if kw_lower in l.lower()]
        meta["keyword_filter"] = keyword

    # Trim to max_lines
    total_lines = len(lines)
    if len(lines) > max_lines:
        lines = lines[-max_lines:]  # Keep most recent

    meta["total_lines"] = total_lines
    meta["returned_lines"] = len(lines)
    meta["truncated"] = total_lines > max_lines

    if not lines:
        return [TextContent(type="text", text=to_json({
            "result": "(no matching log lines)",
            "meta": meta,
        }))]

    return [TextContent(type="text", text=json.dumps({
        "meta": meta,
        "logs": lines,
    }, indent=2))]


def handle_clear_logcat(args: dict) -> list:
    """Clear the logcat buffer."""
    device = dev.get_device()
    device.shell("logcat -c", timeout=5)
    return [TextContent(type="text", text=to_json({"cleared": True}))]

# ---- Screen Description ----

def handle_get_screen_description(args: dict) -> list:
    """Return a concise markdown description of the current screen."""
    from . import analysis as _analysis
    from .view_tree import get_view_xml
    from .window import get_window_info
    try:
        xml_str = get_view_xml()
        wi = get_window_info()
        dialogs = [w for w in wi.get("windows", [])
                   if w.get("isDialog") and w.get("visible")
                   and w.get("package", "") not in ("com.android.systemui",)]
    except Exception:
        xml_str = None
        dialogs = []
    description = _analysis.describe_screen(xml_str, dialogs)
    return [TextContent(type="text", text=description)]


def server_version() -> str:
    """The server version: android_automation.__version__ (never stale metadata)."""
    from . import __version__
    return __version__


def handle_get_capabilities(args: dict) -> list:
    """Return server capabilities, connected devices, and supported features."""
    import platform
    from . import config
    
    # Get connected devices
    devices = []
    try:
        from . import device as _dev
        device_list = _dev.list_all_devices()
        for d in device_list:
            devices.append({
                "serial": d.get("serial"),
                "type": d.get("type", "unknown"),
                "state": d.get("state", "unknown"),
                "model": d.get("model", ""),
                "sdk": d.get("sdk", ""),
                "resolution": d.get("resolution", ""),
                "density": d.get("density", ""),
                "is_selected": d.get("is_selected", False),
            })
    except Exception:
        pass
    
    # Tool counts come from the real profile lists, never a hardcoded number.
    from . import server as _server
    full_names = _server.profile_tool_names("full")
    lean_names = _server.profile_tool_names("lean")

    # Build capabilities response
    capabilities = {
        "version": server_version(),
        "server": "android-automation",
        "protocol": "MCP 2024-11-05",
        "python_version": platform.python_version(),
        "platform": platform.system(),
        "devices": devices,
        "features": [
            "screenshots",
            "ui_tree",
            "flows",
            "sqlite",
            "logcat",
            "annotations",
            "emulator_control",
            "device_power",
            "app_lifecycle",
            "adb_shell",
            "screen_description",
            "element_search",
            "wait_for_element",
            "input_pin",
            "raw_adb",
        ],
        "env": {
            "ANDROID_SERIAL": config.DEVICE_SERIAL or "",
            "PINNED_SERIAL": config.PINNED_SERIAL or "",
            "ADB_HOST": config.ADB_HOST,
            "ADB_PORT": config.ADB_PORT,
            "SCREENSHOT_DIR": str(config.SCREENSHOT_DIR),
            "TOOL_PROFILE": config.TOOL_PROFILE,
        },
        "sessions": {
            "supports_session_id": True,
            "attached": 0,  # Could be enhanced to track active sessions
        },
        "tool_profiles": {
            "full": f"All tools ({len(full_names)})",
            "lean": f"UI loop essentials ({len(lean_names)})",
        },
        "routing": {
            "serial_required_without_session": False,
            "auto_detect": "single online device when no serial/session/default",
            "session_id_keys": ["ai.opencode/sessionID", "mcp/sessionId"],
        },
    }
    
    return [TextContent(type="text", text=to_json(capabilities))]

# ---- Handler registry ----

HANDLERS: dict[str, tuple[Callable, list[str]]] = {
    "get_capabilities": (handle_get_capabilities, []),
    "screenshot": (handle_screenshot, []),
    "get_recovery_screenshot": (handle_get_recovery_screenshot, []),
    "tap": (handle_tap, ["x", "y"]),
    "swipe": (handle_swipe, ["x1", "y1", "x2", "y2"]),
    "scroll": (handle_scroll, []),
    "tap_text": (handle_tap_text, ["label"]),
    "scroll_to_text": (handle_scroll_to_text, ["label"]),
    "scroll_to_end": (handle_scroll_to_end, []),
    "set_text_in": (handle_set_text_in, ["label"]),
    "tap_any": (handle_tap_any, ["labels"]),
    "get_ui_tree": (handle_get_view_tree_unified, []),
    "long_press": (handle_long_press, ["x", "y"]),
    "tap_and_verify": (handle_tap_and_verify, ["x", "y"]),
    "set_text": (handle_set_text, ["text"]),
    "press_key": (handle_press_key, ["key"]),
    "search_elements": (handle_search_elements, []),
    "view_tree_xml": (handle_view_tree_xml, []),
    "get_window_info": (handle_get_window_info, []),
    "find_element": (handle_find_element, []),
    "wait_for_element": (handle_wait_for_element, []),
    "install_apk": (handle_install_apk, ["apk_path"]),
    "get_current_activity": (handle_get_current_activity, []),
    "get_device_info": (handle_get_device_info, []),
    "annotate_box": (handle_annotate_box, ["x1", "y1", "x2", "y2", "label"]),
    "annotate_arrow": (handle_annotate_arrow, ["from_x", "from_y", "to_x", "to_y", "label"]),
    "clear_annotations": (handle_clear_annotations, []),
    "get_annotations": (handle_get_annotations, []),
    "setup_emulator": (handle_setup_emulator, []),
    "list_devices": (handle_list_devices, []),
    "discover_wireless_adb": (handle_discover_wireless_adb, ["ip"]),
    "select_device": (handle_select_device, ["serial"]),
    "start_emulator": (handle_start_emulator, []),
    "stop_emulator": (handle_stop_emulator, []),
    "unlock_emulator": (handle_unlock_emulator, []),
    "dismiss_system_dialogs": (handle_dismiss_system_dialogs, []),
    "disable_animations": (handle_disable_animations, []),
    "launch_package": (handle_launch_package, ["package_name"]),
    "force_stop_app": (handle_force_stop_app, ["package_name"]),
    "clear_app_data": (handle_clear_app_data, ["package_name"]),
    "input_pin": (handle_input_pin, ["pin"]),
    "adb_shell": (handle_adb_shell, ["command", "reason"]),
    "run_as_sqlite3": (handle_run_as_sqlite3, ["package_name", "database", "query"]),

    # ---- Flow Engine (Phase 3) ----
    "run_flow": (handle_run_flow, ["path_or_name"]),
    "run_flow_with_recovery": (handle_run_flow_with_recovery, ["path_or_name"]),
    "list_flows": (handle_list_flows, []),
    "validate_flow": (handle_validate_flow, ["path"]),
    "new_flow": (handle_new_flow, ["name"]),

    # USB Device Management
    "wake_device": (handle_wake_device, []),
    "sleep_device": (handle_sleep_device, []),
    "shutdown_device": (handle_shutdown_device, []),
    "device_status": (handle_device_status, []),
    "keep_screen_on": (handle_keep_screen_on, []),
    "restore_screen_timeout": (handle_restore_screen_timeout, []),
    "lower_brightness": (handle_lower_brightness, []),
    "restore_brightness": (handle_restore_brightness, []),

    # Logcat
    "search_logcat": (handle_search_logcat, []),
    "clear_logcat": (handle_clear_logcat, []),

    # Screen Description
    "get_screen_description": (handle_get_screen_description, []),
    "act": (handle_act, ["steps"]),

    # ---- Consolidated surfaces (schema diet) ----
    "device_power": (handle_device_power, ["action"]),
    "emulator": (handle_emulator, []),
    "annotate": (handle_annotate, []),
    "app": (handle_app, ["action", "package_name"]),
}


def run_tool(name: str, args: dict) -> list:
    if name not in HANDLERS:
        return [TextContent(type="text", text=f"Unknown tool: {name}")]
    handler, _ = HANDLERS[name]
    return handler(args)
