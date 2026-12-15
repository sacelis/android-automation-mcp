"""Rule 1 (clickable overlay) must not delete content inside the overlay."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation import elements
from android_automation.view_tree import collapse_view_xml


def _node(cls, bounds, clickable="false", desc="", text="", rid="", inner=""):
    return (
        f"<node index='0' text='{text}' class='{cls}' package='com.example.app' "
        f"resource-id='{rid}' content-desc='{desc}' checkable='false' "
        f"checked='false' clickable='{clickable}' enabled='true' "
        f"focusable='false' focused='false' scrollable='false' "
        f"long-clickable='false' password='false' selected='false' "
        f"bounds='{bounds}'>{inner}</node>"
    )


FULL = "[0,388][1080,2337]"
MARKERS = [
    ("Place A $100.", "[344,1719][476,1809]"),
    ("Place B $200.", "[486,1640][627,1730]"),
    ("Place C $300.", "[100,900][232,990]"),
]


def _wrap(inner):
    return (
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?><hierarchy "
        "rotation='0'>"
        + _node("android.widget.FrameLayout", FULL, inner=inner)
        + "</hierarchy>"
    )


def _map_xml():
    markers = "".join(
        _node("android.view.View", b, clickable="true", desc=d + ", button.")
        for d, b in MARKERS
    )
    texture = _node("android.view.TextureView", FULL, clickable="true",
                    desc="Map of search results", inner=markers)
    return _wrap(texture)


def test_markers_inside_clickable_container_survive():
    collapsed = collapse_view_xml(_map_xml())
    found = elements.search_elements(collapsed, content_desc="$")
    assert len(found) == len(MARKERS)
    for label, _ in MARKERS:
        assert label in collapsed


def test_container_content_desc_is_kept():
    collapsed = collapse_view_xml(_map_xml())
    assert "Map of search results" in collapsed


def test_empty_unlabelled_overlay_is_still_removed():
    overlay = _node("android.view.View", FULL, clickable="true")
    collapsed = collapse_view_xml(_wrap(overlay))
    # overlay gone, parent took over clickable
    assert collapsed.count("<node") == 1
    assert "clickable='true'" in collapsed or 'clickable="true"' in collapsed
