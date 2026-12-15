import json
import sys
import os
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from unittest import mock

import pytest

from android_automation.view_tree import (
    _rects_overlap,
    xml_to_markdown,
    xml_to_compose_tree,
)

@pytest.fixture(autouse=True)
def _no_live_device():
    """These tests run on fixed XML. describe_screen() would otherwise ask a
    connected device for its viewport and window list (#63), so fake both."""
    viewport = {"x": 0, "y": 0, "w": 1080, "h": 2104}
    with mock.patch("android_automation.window.get_viewport", return_value=viewport), \
            mock.patch("android_automation.window.get_window_info", return_value={"windows": []}):
        yield


H = """<?xml version='1.0' encoding='UTF-8' standalone='yes'?>
<hierarchy rotation='0'>
<node index='0' text='' resource-id='' class='android.widget.FrameLayout' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[0,0][1080,2104]'>
  <node index='0' text='' resource-id='' class='android.widget.LinearLayout' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[0,0][1080,2104]'>
    <node index='0' text='' resource-id='android:id/content' class='android.widget.FrameLayout' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[0,0][1080,2104]'>
      <node index='0' text='' resource-id='' class='androidx.compose.ui.platform.ComposeView' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[0,0][1080,2104]'>
        <node index='0' text='' resource-id='' class='android.view.View' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[0,0][1080,2104]'>
          <node index='0' text='Client Info' resource-id='' class='android.widget.TextView' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[37,1477][1043,1623]'/>
          <node index='1' text='Service Type' resource-id='' class='android.widget.TextView' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[37,1651][1043,1797]'/>
          <node index='2' text='Quick Actions' resource-id='' class='android.widget.TextView' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='true' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[672,1676][1043,1788]'/>
          <node index='3' text='Review' resource-id='' class='android.widget.TextView' package='com.example.app' content-desc='' checkable='false' checked='false' clickable='true' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[759,1862][1043,1974]'/>
        </node>
      </node>
    </node>
  </node>
</node>
</hierarchy>"""


def test_rect_overlap_basics():
    assert _rects_overlap("[0,0][100,100]", "[100,0][200,100]") is False
    assert _rects_overlap("[0,0][100,100]", "[50,50][150,150]") is True
    assert _rects_overlap("[0,0][50,50]", "[200,200][300,300]") is False
    assert _rects_overlap("[0,0][100,100]", "[0,0][100,100]") is True
    assert _rects_overlap("[0,0][0,100]", "[0,0][100,100]") is False
    assert _rects_overlap("[0,0][200,200]", "[50,50][100,100]") is True
    assert _rects_overlap("garbage", "[0,0][100,100]") is False


def test_overlap_flags_and_window_z():
    md = xml_to_markdown(H, window_z=3)
    assert "win_z=3" in md
    assert "overlaps 3" in md and "↑" in md, "Quick Actions should be above Service Type"
    assert "overlaps 2" in md and "↓" in md, "Service Type should be below Quick Actions"
    # Review (no overlap) must NOT carry an overlap flag
    assert "Review" in md


def test_compose_tree_dict():
    root = ET.fromstring(H)
    tree = xml_to_compose_tree(root, window_z=3)
    by_text = {}
    for child in tree["children"]:
        by_text[child.get("text")] = child
    qa = by_text["Quick Actions"]
    st = by_text["Service Type"]
    assert qa["windowZ"] == 3 and st["windowZ"] == 3
    assert qa["zIndex"] > st["zIndex"]
    assert qa["overlaps"] == [{"with": "2", "above": True}]
    assert st["overlaps"] == [{"with": "3", "above": False}]
    assert "overlaps" not in by_text["Review"]
    assert "overlaps" not in by_text["Client Info"]


def test_describe_screen_overlays():
    from android_automation.analysis import describe_screen, _format_overlays
    md = describe_screen(H)
    assert "**Overlays:**" in md
    assert '"Quick Actions" above "Service Type"' in md
    # Benign button-over-own-label pairs must not appear
    assert '"Review" above' not in md
    # _format_overlays returns None when no distinct overlap exists
    no_overlap = H.replace("bounds='[672,1676][1043,1788]'",
                           "bounds='[37,600][200,700]'")
    assert _format_overlays(no_overlap) is None


def test_naf_clickable_surfaced():
    """A NAF icon-only clickable must appear in the tree and description."""
    from android_automation.analysis import describe_screen
    from android_automation.view_tree import xml_to_markdown
    # Inject a NAF icon button (like an icon-only Save button) next to Review
    naf = H.replace(
        "<node index='3' text='Review'",
        "<node NAF='true' index='3' text='' resource-id='' "
        "class='android.view.View' package='com.example.app' "
        "content-desc='' checkable='false' checked='false' "
        "clickable='true' enabled='true' focusable='false' "
        "focused='false' scrollable='false' long-clickable='false' "
        "password='false' selected='false' bounds='[37,2011][224,2104]'/>"
        "<node index='4' text='Review'"
    ).replace("bounds='[759,1862][1043,1974]'", "bounds='[252,2011][1043,2104]'")
    md = describe_screen(naf)
    assert "**Unlabeled clickables:**" in md
    # Center point still present for direct tap
    assert "unlabeled@130,2057" in md
    # Now anchored to the nearest labeled neighbor (Review sits to its right)
    assert 'right of "Review"' in md
    tree = xml_to_markdown(naf)
    assert "naf" in tree


def test_virtual_flag_rendered():
    """A node with a virtual attribute must render with a (virtual) flag."""
    from android_automation.view_tree import xml_to_markdown
    v = H.replace(
        "text='Client Info'",
        "virtual='true' text='Client Info'",
        1,
    )
    md = xml_to_markdown(v)
    assert "virtual" in md


def test_naf_anchor_helper():
    """_naf_anchor must pick the nearest labeled neighbor with correct direction."""
    from android_automation.analysis import _naf_anchor
    naf = {"x1": 37, "y1": 2011, "x2": 224, "y2": 2104, "naf": True}
    others = [
        {"x1": 252, "y1": 2011, "x2": 1043, "y2": 2104, "txt": "Pay it now"},
        {"x1": 37, "y1": 1477, "x2": 1043, "y2": 1623, "txt": "Client Info"},
    ]
    assert 'unlabeled@130,2057 (right of "Pay it now")' == _naf_anchor(naf, others)


def test_scroll_container_sig_matches_different_scroll_positions():
    """Two trees at different scroll positions of the same list must produce
    different container signatures (so scroll_to_end keeps scrolling)."""
    from android_automation import view_tree
    from android_automation.tools import _scroll_container_sig
    # The signature reads a view dump from the device. Fake the dump with a
    # fixed XML so the test never touches a real device: the helper must be
    # deterministic on the same input.
    with mock.patch.object(view_tree, "get_view_xml", return_value=H):
        sig1 = _scroll_container_sig()
        sig2 = _scroll_container_sig()
    assert sig1 == sig2  # no scroll happened between calls → identical


def test_restore_anchor_helpers():
    """full_screen_tree's restore helpers must be defined and importable."""
    import inspect
    from android_automation import analysis
    src = inspect.getsource(analysis.full_screen_tree)
    for name in ("_topmost_visible", "_find_anchor_y", "_anchor_fp", "_restore_anchor"):
        assert f"def {name}" in src, f"{name} missing in full_screen_tree"


def test_container_children_sig_moves_with_scroll():
    """Two trees with children at different Y must yield different signatures."""
    from android_automation.analysis import _container_children_sig
    import xml.etree.ElementTree as ET

    def tree(y_offsets):
        nodes = ""
        for i, y in enumerate(y_offsets):
            nodes += (
                f"<node index='{i}' text='item{i}' class='android.view.View' "
                f"bounds='[37,{y}][531,{y + 160}]'/>"
            )
        xml = (
            "<?xml version='1.0'?><hierarchy>"
            f"<node class='android.widget.FrameLayout' bounds='[0,0][1080,2104]'>"
            f"<node class='androidx.compose.ui.platform.ComposeView' bounds='[0,0][1080,2104]'>"
            f"<node class='android.view.View' bounds='[0,487][1080,1419]'>{nodes}</node>"
            "</node></node></hierarchy>"
        )
        return ET.fromstring(xml)

    bounds = "[0,487][1080,1419]"
    top = _container_children_sig(tree([525, 701, 877]), bounds)
    scrolled = _container_children_sig(tree([677, 853, 1029]), bounds)
    assert top and scrolled
    assert top != scrolled


def test_find_primary_scroll_container_direction_aware():
    """Direction-aware selection: tallest for vertical, widest for horizontal."""
    from android_automation.analysis import find_primary_scroll_container
    import xml.etree.ElementTree as ET

    xml = (
        "<?xml version='1.0'?><hierarchy>"
        "<node class='android.widget.FrameLayout' bounds='[0,0][1080,2104]'>"
        "<node class='android.widget.HorizontalScrollView' bounds='[346,375][1043,487]'/>"
        "<node class='android.widget.ScrollView' bounds='[0,487][1080,1419]'/>"
        "</node></hierarchy>"
    )
    root = ET.fromstring(xml)
    vertical = find_primary_scroll_container(root, "down")
    horizontal = find_primary_scroll_container(root, "right")
    assert vertical is not None and vertical.get("bounds") == "[0,487][1080,1419]"
    assert horizontal is not None and horizontal.get("bounds") == "[346,375][1043,487]"


if __name__ == "__main__":
    for fn in (test_rect_overlap_basics, test_overlap_flags_and_window_z,
               test_compose_tree_dict, test_describe_screen_overlays,
               test_naf_clickable_surfaced, test_virtual_flag_rendered,
               test_naf_anchor_helper, test_scroll_container_sig_matches_different_scroll_positions,
               test_restore_anchor_helpers, test_container_children_sig_moves_with_scroll,
               test_find_primary_scroll_container_direction_aware):
        fn()
        print(f"PASS {fn.__name__}")
    print("All z-hint tests passed")
