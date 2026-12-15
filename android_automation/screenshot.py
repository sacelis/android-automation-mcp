from __future__ import annotations

import io
import re
import time
import xml.etree.ElementTree as ET
from typing import Optional

import adbutils

from .pil_compat import PIL_AVAILABLE, Image, ImageDraw, ImageFont

from . import config
from .models import Annotation
from .device import get_device
from .view_tree import parse_bounds_rect, collapse_xml, get_view_xml

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BASELINE_WIDTH = 1080
SCALE_MULTIPLIER = 2.5


def capture_screenshot(device: Optional[adbutils.AdbDevice] = None) -> bytes:
    if device is None:
        device = get_device()
    data = device.shell("screencap -p", encoding=None, timeout=config.SHELL_TIMEOUT_SCREENCAP)
    if data.startswith(b"\x89PNG"):
        return data
    return data.strip()


def _compute_scale(img_size: tuple[int, int]) -> float:
    return (img_size[0] / BASELINE_WIDTH) * SCALE_MULTIPLIER


def _resolve_font(scale: float) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(FONT_PATH, max(8, int(14 * scale)))
    except OSError:
        return ImageFont.load_default()


def render_annotations(png_bytes: bytes, annotations: list[Annotation]) -> tuple[bytes, list[Annotation]]:
    if not annotations:
        return png_bytes, []
    if not PIL_AVAILABLE:
        return png_bytes, []

    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    scale = _compute_scale(img.size)
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _resolve_font(scale)

    kept: list[Annotation] = []
    for a in annotations:
        a.draw(draw, font, scale=scale, img_size=img.size)
        a.remaining -= 1
        if a.remaining > 0:
            kept.append(a)

    img = Image.alpha_composite(img, overlay).convert("RGB")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), kept


def _ui_node_clickable_rects(root: ET.Element, build_tree_fn) -> list[tuple[int, int, int, int, str]]:
    """Get clickable element rects from a UiNode tree (handles synthesized clickable)."""
    from .view_tree import build_ui_tree, collapse_xml
    collapsed = collapse_xml(root)
    tree = build_ui_tree(collapsed)
    rects: list[tuple[int, int, int, int, str]] = []

    def _walk(node):
        if node.clickable:
            m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.bounds)
            if m:
                fp = f"{node.type}|{node.text}|{node.content_desc}|{node.resource_id}|{m[1]}|{m[3]}"
                for c in node.children:
                    fp += f"|{c.type}|{c.text}"
                rects.append((int(m[1]), int(m[2]), int(m[3]), int(m[4]), fp))
        for c in node.children:
            _walk(c)

    _walk(tree)
    return rects


def capture_long_screenshot(
    max_scrolls: int = 15,
    direction: str = "down",
    percentage: float = 0.6,
) -> dict:
    if not PIL_AVAILABLE:
        png = capture_screenshot()
        ts = int(time.time() * 1000)
        path = config.SCREENSHOT_DIR / f"long_screenshot_{ts}.png"
        path.write_bytes(png)
        return {
            "path": str(path),
            "width": 0,
            "height": 0,
            "note": "Pillow not installed; returned a single screenshot",
        }

    from . import analysis as _analysis
    from .view_tree import build_ui_tree

    def _collect_clickable_rects(root_xml: bytes | str,
                                  region: tuple[int, int, int, int] | None,
                                  y_offset: int,
                                  seen: set[str],
                                  rects: list[tuple[int, int, int, int]]):
        rx1, ry1, rx2, ry2 = region if region else (0, 0, 99999, 99999)
        all_rects = _ui_node_clickable_rects(ET.fromstring(root_xml), build_ui_tree)
        for ex1, ey1, ex2, ey2, fp in all_rects:
            if not (rx1 <= ex1 < rx2 and ry1 <= ey1 < ry2):
                continue
            if fp in seen:
                continue
            seen.add(fp)
            gy1 = y_offset + (ey1 - ry1)
            gy2 = y_offset + (ey2 - ry1)
            rects.append((ex1, gy1, ex2, gy2))

    initial_xml = get_view_xml()
    initial_root = ET.fromstring(initial_xml)
    collapsed = collapse_xml(initial_root)
    sc_el = _analysis.find_primary_scroll_container(collapsed)
    if sc_el is None:
        png = capture_screenshot()
        ts = int(time.time() * 1000)
        path = config.SCREENSHOT_DIR / f"long_screenshot_{ts}.png"
        path.write_bytes(png)
        return {"path": str(path), "width": 0, "height": 0,
                "note": "No scrollable container found"}

    sc_bounds = sc_el.get("bounds", "")
    sx1, sy1, sx2, sy2 = parse_bounds_rect(sc_bounds)

    initial_png = capture_screenshot()
    initial_img = Image.open(io.BytesIO(initial_png))
    img_w, img_h = initial_img.size

    header = initial_img.crop((0, 0, img_w, sy1))
    footer = initial_img.crop((0, sy2, img_w, img_h))
    scroll_panels: list[Image.Image] = []
    scroll_panels.append(initial_img.crop((sx1, sy1, sx2, sy2)))

    seen_fps: set[str] = set()
    clickable_rects: list[tuple[int, int, int, int]] = []

    _collect_clickable_rects(initial_xml, (0, 0, img_w, sy1), 0, seen_fps, clickable_rects)
    _collect_clickable_rects(initial_xml, (sx1, sy1, sx2, sy2), sy1, seen_fps, clickable_rects)

    def _ui_node_y_map(xml_str: str):
        """Build {(type|text|content_desc|resource_id|x1|x2): y1} for elements in scroll container,
        using UiNode tree which has synthesized clickable flags."""
        from .view_tree import build_ui_tree, collapse_xml
        r = ET.fromstring(xml_str)
        c = collapse_xml(r)
        tree = build_ui_tree(c)
        m = {}
        def _walk(node):
            bm = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.bounds)
            if bm and (sx1 <= int(bm[1]) < sx2 and sy1 <= int(bm[2]) < sy2):
                fp = f"{node.type}|{node.text}|{node.content_desc}|{node.resource_id}|{bm[1]}|{bm[3]}"
                for ch in node.children:
                    fp += f"|{ch.type}|{ch.text}"
                m[fp] = int(bm[2])
            for ch in node.children:
                _walk(ch)
        _walk(tree)
        return m

    pre_xml = initial_xml
    scrolled = 0
    for step in range(max_scrolls):
        pre_map = _ui_node_y_map(pre_xml)

        sr = _analysis.perform_scroll(
            direction=direction, percentage=percentage,
            speed="normal", anchor="center",
        )
        if "error" in sr:
            break
        time.sleep(0.5)
        scrolled += 1

        png = capture_screenshot()
        img = Image.open(io.BytesIO(png))
        new_region = img.crop((sx1, sy1, sx2, sy2))

        try:
            new_xml = get_view_xml()
        except Exception:
            scroll_panels.append(new_region)
            break

        post_map = _ui_node_y_map(new_xml)
        common = set(pre_map.keys()) & set(post_map.keys())
        if common:
            deltas = [post_map[fp] - pre_map[fp] for fp in common]
            scroll_amount = abs(int(sum(deltas) / len(deltas)))
        else:
            scroll_amount = 0

        overlap = max(0, (sy2 - sy1) - scroll_amount)

        panel_y = sy1 + sum(p.height for p in scroll_panels)
        if 0 < overlap < new_region.height:
            new_part = new_region.crop((0, overlap, new_region.width, new_region.height))
            panel_y -= overlap
        else:
            new_part = new_region
        scroll_panels.append(new_part)

        _collect_clickable_rects(new_xml, (sx1, sy1, sx2, sy2),
                                  panel_y, seen_fps, clickable_rects)

        pre_xml = new_xml

        can_more = sr.get("canScrollMore", {})
        if not can_more.get(direction):
            break

    total_scroll_h = sum(p.height for p in scroll_panels)
    footer_y_base = sy1 + total_scroll_h
    _collect_clickable_rects(initial_xml, (0, sy2, img_w, img_h),
                              footer_y_base, seen_fps, clickable_rects)

    total_h = header.height + total_scroll_h + footer.height
    stitched = Image.new("RGB", (img_w, total_h))
    y_off = 0
    stitched.paste(header, (0, y_off))
    y_off += header.height
    for panel in scroll_panels:
        stitched.paste(panel, (sx1, y_off))
        y_off += panel.height
    stitched.paste(footer, (0, y_off))

    draw = ImageDraw.Draw(stitched)
    for rx1, ry1, rx2, ry2 in clickable_rects:
        draw.rectangle([rx1, ry1, rx2, ry2], outline="#ff4444", width=2)

    buf = io.BytesIO()
    stitched.save(buf, format="PNG")
    ts = int(time.time() * 1000)
    fname = f"long_screenshot_{ts}.png"
    path = config.SCREENSHOT_DIR / fname
    path.write_bytes(buf.getvalue())

    return {
        "path": str(path),
        "width": stitched.width,
        "height": stitched.height,
        "scrollsPerformed": scrolled,
        "panelsStitched": len(scroll_panels),
        "clickableElementsAnnotated": len(clickable_rects),
    }
