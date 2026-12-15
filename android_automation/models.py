from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Optional, Literal
import json


# ---------------------------------------------------------------------------
# Annotation models
# ---------------------------------------------------------------------------

FALLBACK_COLORS: dict[str, str] = {
    "red": "#ff0000", "green": "#00ff00", "blue": "#0000ff",
    "yellow": "#ffff00", "cyan": "#00ffff", "magenta": "#ff00ff",
    "orange": "#ffa500", "purple": "#800080", "white": "#ffffff",
    "black": "#000000",
}


def _resolve_color(color: str) -> str:
    c = color.strip().lower()
    return FALLBACK_COLORS.get(c, c)


@dataclass
class Annotation:
    remaining: int = 3

    def draw(self, draw: Any, font: Any, scale: float = 1.0, img_size: tuple[int, int] | None = None):
        raise NotImplementedError


@dataclass
class ToastAnnotation(Annotation):
    message: str = ""
    x: int = 0
    y: int = 0
    level: Literal["info", "warn", "error"] = "info"

    LEVEL_COLORS = {
        "info": ("#333333", "#ffffff"),
        "warn": ("#f0ad4e", "#1a1a1a"),
        "error": ("#d9534f", "#ffffff"),
    }

    def draw(self, draw, font, scale=1.0, img_size=None):
        bg, fg = self.LEVEL_COLORS.get(self.level, self.LEVEL_COLORS["info"])
        padding_x = int(12 * scale)
        padding_y = int(8 * scale)
        text = f"  {self.message}  "
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        if img_size:
            img_w, img_h = img_size
        else:
            img_w, img_h = draw.im.size
        x = max(4, min(self.x, img_w - tw - padding_x * 2))
        y = max(4, min(self.y, img_h - th - padding_y * 2))
        rx = ry = max(4, int(th // 3))
        draw.rounded_rectangle(
            [x, y, x + tw + padding_x * 2, y + th + padding_y * 2],
            radius=max(rx, ry),
            fill=bg,
        )
        draw.text((x + padding_x, y + padding_y), text, fill=fg, font=font)


@dataclass
class BoxAnnotation(Annotation):
    x1: int = 0
    y1: int = 0
    x2: int = 0
    y2: int = 0
    label: str = ""
    color: str = "red"

    def draw(self, draw, font, scale=1.0, img_size=None):
        resolved = _resolve_color(self.color)
        width = max(1, int(3 * scale))
        draw.rectangle([self.x1, self.y1, self.x2, self.y2], outline=resolved, width=width)
        if self.label and font:
            bbox = draw.textbbox((0, 0), self.label, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            ly = max(0, self.y1 - th - int(6 * scale))
            draw.rectangle(
                [self.x1, ly, self.x1 + tw + int(8 * scale), ly + th + int(4 * scale)],
                fill=resolved,
            )
            draw.text((self.x1 + int(4 * scale), ly + int(2 * scale)), self.label, fill="white", font=font)


@dataclass
class ArrowAnnotation(Annotation):
    from_x: int = 0
    from_y: int = 0
    to_x: int = 0
    to_y: int = 0
    label: str = ""
    color: str = "#ff9800"
    label_bg: bool = True

    def draw(self, draw, font, scale=1.0, img_size=None):
        import math
        resolved = _resolve_color(self.color)
        width = max(1, int(3 * scale))
        draw.line(
            [self.from_x, self.from_y, self.to_x, self.to_y],
            fill=resolved, width=width,
        )
        angle = math.atan2(self.to_y - self.from_y, self.to_x - self.from_x)
        arrow_len = int(12 * scale)
        for offset in (-0.4, 0.4):
            ax = self.to_x - arrow_len * math.cos(angle + offset)
            ay = self.to_y - arrow_len * math.sin(angle + offset)
            draw.line([self.to_x, self.to_y, ax, ay], fill=resolved, width=width)
        if self.label and font:
            mid_x = (self.from_x + self.to_x) // 2
            mid_y = (self.from_y + self.to_y) // 2
            perp_angle = angle + math.pi / 2
            offset_px = int(12 * scale)
            lx = mid_x + offset_px * math.cos(perp_angle)
            ly = mid_y + offset_px * math.sin(perp_angle)
            if img_size:
                lx = max(4, min(lx, img_size[0] - 100))
                ly = max(4, min(ly, img_size[1] - 20))
            if self.label_bg:
                bbox = draw.textbbox((0, 0), self.label, font=font)
                tw = bbox[2] - bbox[0]
                th = bbox[3] - bbox[1]
                bg_pad = int(4 * scale)
                draw.rounded_rectangle(
                    [lx - bg_pad, ly - bg_pad, lx + tw + bg_pad, ly + th + bg_pad],
                    radius=int(4 * scale),
                    fill=(0, 0, 0, 200),
                )
            draw.text((lx, ly), self.label, fill=resolved, font=font)


# ---------------------------------------------------------------------------
# Response types
# ---------------------------------------------------------------------------


# Compact JSON: indent=2 costs ~32% more bytes (measured on a real
# search_elements result: 24,530 B -> 16,694 B) for whitespace no model reads.
# Tool results are permanent context, so the default is compact; humans who want
# pretty output are reading logs, not tool results.
_JSON_KWARGS = {"separators": (",", ":"), "default": str}


def to_json(obj: Any, pretty: bool = False) -> str:
    """Serialize a tool result. Compact by default (see _JSON_KWARGS)."""
    value = obj.to_dict() if isinstance(obj, Model) else obj
    if pretty:
        return json.dumps(value, indent=2, default=str)
    return json.dumps(value, **_JSON_KWARGS)


def to_text(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    return to_json(obj)


class Model:
    def to_dict(self) -> dict:
        return asdict(self)

    def to_text(self) -> str:
        return to_json(self)


class MCPResult(dict):
    pass


@dataclass
class AnnotationResult(Model):
    action: str = ""
    annotation_type: str = ""
    count: int = 0
    details: str = ""


@dataclass
class DeviceInfo(Model):
    model: str = ""
    sdk: int | str = 0
    resolution: str = ""
    dpi: int | str = 0
    serial: str = ""


@dataclass
class ScreenshotResult(Model):
    path: str = ""
    size_bytes: int = 0
    width: int = 0
    height: int = 0


@dataclass
class ScrollResult(Model):
    scrolled: bool = False
    direction: str = ""
    distance_px: int = 0
    from_pos: tuple[int, int] = (0, 0)
    to_pos: tuple[int, int] = (0, 0)
    container: str = ""
    duration_ms: int = 0
    can_scroll_more: dict = field(default_factory=dict)
    overflow: dict = field(default_factory=dict)
    needs_more_scroll: bool = False
    hint: str = ""


@dataclass
class ExploreScrollResult(Model):
    explored: bool = True
    scrolls_performed: int = 0
    total_elements_discovered: int = 0
    had_scrollable_container: bool = False
    scroll_steps: list = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    reached_end: bool = False
    hint: str = ""


@dataclass
class TapAndVerifyExpectation(Model):
    expect: Any = None
    got: Any = None
    passed: bool = False


@dataclass
class TapAndVerifyResult(Model):
    tapped: tuple[int, int] = (0, 0)
    expectations: dict = field(default_factory=dict)
    all_passed: bool = False
    diff: dict = field(default_factory=dict)
    view_tree: Optional[str] = None


@dataclass
class SetTextResult(Model):
    text: str = ""
    clear_text: bool = True
    hide_keyboard: bool = True
    steps: list = field(default_factory=list)
    typed_text: Optional[str] = None


@dataclass
class SearchElementsResult(Model):
    found: bool = False
    count: int = 0
    matches: list = field(default_factory=list)
    clicked: bool = False
    x: Optional[int] = None
    y: Optional[int] = None
    click_warning: Optional[str] = None

    def to_text(self) -> str:
        if self.clicked and self.count == 1:
            return to_json({"clicked": True, "x": self.x, "y": self.y,
                            "match": self.matches[0] if self.matches else None,
                            "total_matches": 1})
        d = {"found": self.found, "count": self.count, "matches": self.matches}
        if self.click_warning:
            d["click_warning"] = self.click_warning
        return to_json(d)


@dataclass
class WaitForElementResult(Model):
    found: bool = False
    bounds: str = ""
    x: int = 0
    y: int = 0
    text: str = ""
    resource_id: str = ""
    content_desc: str = ""
    class_name: str = ""
    clickable: bool = False
    timeout_ms: int = 30000
    search_desc: str = ""


@dataclass
class ActivityResult(Model):
    activity: str = ""


@dataclass
class SetupEmulatorResult(Model):
    ready: bool = False
    serial: str = ""
    session: str = ""
    device: DeviceInfo = field(default_factory=DeviceInfo)
    lock: dict = field(default_factory=dict)
    apk_installed: Optional[bool] = None
    steps: list = field(default_factory=list)
    error: Optional[str] = None
    action: Optional[str] = None


@dataclass
class StartActivityResult(Model):
    status: str = ""
    current_activity: str = ""
    component: str = ""
    note: Optional[str] = None


@dataclass
class LockStatus(Model):
    locked: bool = False
    pid: Optional[int] = None
    idle_seconds: int = 0
    ttl_seconds: int = 300
    holder_alive: bool = False
    is_ours: bool = False


@dataclass
class UnlockResult(Model):
    status: str = "unlocked"
    was_locked: bool = False
    previous_holder_pid: Optional[int] = None
    now_locked: bool = False


@dataclass
class SnapshotResult(Model):
    status: str = ""
    snapshot: str = ""
    session: str = ""
    serial: str = ""
    detail: str = ""
    note: Optional[str] = None


@dataclass
class CompareScreenshotResult(Model):
    match: bool = False
    similarity: float = 0.0
    threshold: float = 0.95
    diff_pixels: int = 0
    total_pixels: int = 0
    diff_percent: float = 0.0


@dataclass
class DeviceEntry(Model):
    """A single device entry in the device list."""
    serial: str = ""
    state: str = ""
    type: str = ""  # "usb", "wifi", or "emulator"
    model: str = ""  # device model name
    product: str = ""  # product codename
    transport_id: str = ""
    active: bool = False  # is this the session's selected device?
    lease: dict = field(default_factory=dict)  # lease_status() for this device
    queue: dict = field(default_factory=dict)  # {length, position}


@dataclass
class ListDevicesResult(Model):
    active_serial: str = ""
    session: str = ""
    active_online: bool = False
    all_devices: list = field(default_factory=list)
    unauthorized_devices: list = field(default_factory=list)
    lock: dict = field(default_factory=dict)
    hint: str = ""
    # Where active_serial came from (#31): "session" (this session's
    # select_device), "process_default" (legacy single-session default), or
    # "auto_detect"/"" when nothing was selected.
    active_source: str = ""


@dataclass
class SelectDeviceResult(Model):
    status: str = ""  # "acquired" | "busy" | "not_found" | "error"
    serial: str = ""
    device_type: str = ""
    device: DeviceInfo = field(default_factory=DeviceInfo)
    lease: dict = field(default_factory=dict)
    queue_position: Optional[int] = None
    holder_pid: Optional[int] = None
    holder_idle_seconds: Optional[int] = None
    message: str = ""


@dataclass
class AdbShellResult(Model):
    command: str = ""
    reason: str = ""
    output: str = ""
    warning: str = ""


@dataclass
class ClearAppDataResult(Model):
    package: str = ""
    result: str = ""


@dataclass
class InputPinResult(Model):
    pin: str = ""
    method: str = ""
    results: list = field(default_factory=list)
    error: Optional[str] = None
    action: Optional[str] = None


@dataclass
class SqliteQueryResult(Model):
    package_name: str = ""
    database: str = ""
    query: str = ""
    output: str = ""
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# UI Tree node — structured representation of a view-tree element
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# USB Device Management results
# ---------------------------------------------------------------------------


@dataclass
class WakeDeviceResult(Model):
    woken: bool = False
    method: str = ""
    steps: list = field(default_factory=list)


@dataclass
class DeviceStatusResult(Model):
    serial: str = ""
    device_type: str = ""
    screen_on: Optional[bool] = None
    battery: dict = field(default_factory=dict)
    wifi: Optional[bool] = None
    online: bool = True


@dataclass
class SetScreenTimeoutResult(Model):
    action: str = ""
    timeout_seconds: int = 0
    original_timeout: Optional[int] = None


@dataclass
class BrightnessResult(Model):
    action: str = ""
    brightness: int = 0
    original_brightness: Optional[int] = None
    original_mode: Optional[int] = None


# ---------------------------------------------------------------------------
# UI Tree node — structured representation of a view-tree element
# ---------------------------------------------------------------------------


@dataclass
class UiNode(Model):
    """A single node in the structured UI tree.

    Uses our own semantic types (Text, Button, Chip, Item, Container,
    ScrollContainer, Input, Image, Switch, CheckBox, View) instead of
    raw Android class names.
    """
    type: str = "View"
    id: str = ""
    bounds: str = ""
    text: str = ""
    content_desc: str = ""
    clickable: bool = False
    selected: bool = False
    scrollable: bool = False
    checkable: bool = False
    checked: bool = False
    focused: bool = False
    enabled: bool = True
    resource_id: str = ""
    hint: str = ""
    naf: bool = False
    z_index: int = 0
    window_z: int | None = None
    overlaps: list = field(default_factory=list)
    virtual: bool = False
    children: list = field(default_factory=list)
