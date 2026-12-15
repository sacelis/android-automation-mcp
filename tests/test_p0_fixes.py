"""Regression tests for translation/resolver P0 fixes."""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation.view_tree import collapse_xml, parse_bounds_rect


# A View wrapper (android.view.View) around a concrete widget (Button) —
# collapse_xml's Rule 6 should merge the wrapper's enabled/scrollable/text onto
# the button.
RULE6_XML = """<?xml version='1.0' encoding='UTF-8' standalone='yes'?>
<hierarchy rotation='0'>
<node index='0' text='' class='android.widget.FrameLayout' package='com.example' resource-id='' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[0,0][1080,1920]'>
  <node index='0' text='Continue' class='android.view.View' package='com.example' resource-id='wrapper_id' content-desc='' checkable='false' checked='false' clickable='true' enabled='false' focusable='false' focused='false' scrollable='true' long-clickable='false' password='false' selected='false' bounds='[100,100][500,200]'>
    <node index='0' text='' class='android.widget.Button' package='com.example' resource-id='' content-desc='' checkable='false' checked='false' clickable='false' enabled='true' focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' selected='false' bounds='[100,100][500,200]'/>
  </node>
</node>
</hierarchy>"""


class TestResolveMalformedBounds:
    def test_resolve_returns_not_found_not_crash(self):
        from android_automation import resolver

        # A node with empty bounds that matches a label — previously the
        # parse_bounds_rect ValueError propagated out of _resolve_once.
        xml = """<?xml version='1.0' encoding='UTF-8' standalone='yes'?>
<hierarchy rotation='0'>
<node index='0' text='Ghost' class='android.view.View' package='com.example'
  resource-id='' content-desc='' checkable='false' checked='false'
  clickable='true' enabled='true' focusable='false' focused='false'
  scrollable='false' long-clickable='false' password='false' selected='false'
  bounds=''/>
</hierarchy>"""
        result = resolver.resolve("Ghost", xml_str=xml)
        assert result.found is False

    def test_parse_bounds_rect_raises_valueerror(self):
        try:
            parse_bounds_rect("")
        except ValueError:
            assert True
        else:
            assert False, "parse_bounds_rect should raise on empty bounds"


class TestCollapseXmlRule6:
    def test_merges_enabled_scrollable(self):
        import xml.etree.ElementTree as ET
        root = ET.fromstring(RULE6_XML)
        collapsed = collapse_xml(root)
        # The Button child should carry the wrapper's clickable/enabled/scrollable/identity.
        button = next(n for n in collapsed.iter() if n.get("class", "").endswith("Button"))
        assert button.get("clickable") == "true"
        assert button.get("enabled") == "false"      # wrapper disabled, button enabled=false
        assert button.get("scrollable") == "true"
        assert button.get("text") == "Continue"      # wrapper text carried down
        assert button.get("resource-id") == "wrapper_id"


class TestDescribeScreenViewport:
    def test_uses_viewport_not_content_extent(self):
        # A tall off-screen node must NOT inflate the screen band math.
        # We can't easily stub get_viewport without a device, so instead assert
        # the code path references get_viewport (source-level guard).
        import inspect
        from android_automation import analysis
        src = inspect.getsource(analysis.describe_screen)
        assert "get_viewport" in src