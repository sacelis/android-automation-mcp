"""Tests for the objects format in get_ui_tree."""

import json
import xml.etree.ElementTree as ET
from unittest.mock import patch

import pytest

from android_automation import analysis, tools, device as dev, view_tree as vt, window


class MockDevice:
    serial = "emulator-5554"
    prop = {"ro.product.model": "Pixel 7", "ro.build.version.sdk": "33"}

    def shell(self, cmd, timeout=5):
        if "wm size" in cmd:
            return "Physical size: 1080x2400"
        if "wm density" in cmd:
            return "Physical density: 420"
        return ""


@pytest.fixture(autouse=True)
def mock_device():
    """Mock device and view tree for testing."""
    # Modules that did `from .device import get_device` keep their own name,
    # so patch every one of them, or the call reaches the real adb (#63).
    fake_device = lambda *a, **k: MockDevice()
    xml_text = """<hierarchy>
  <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]" clickable="false" enabled="true">
    <node class="android.widget.Button" bounds="[100,100][300,200]" clickable="true" enabled="true" text="Login" resource-id="com.app:id/login_btn" content-desc="Login button"/>
    <node class="android.widget.EditText" bounds="[100,300][900,400]" clickable="true" enabled="true" text="" hint="Email" resource-id="com.app:id/email"/>
  </node>
</hierarchy>"""
    with patch.object(dev, "get_device", fake_device), \
            patch.object(analysis, "get_device", fake_device), \
            patch.object(window, "get_device", fake_device), \
            patch.object(vt, "get_device", fake_device), \
            patch.object(vt, "get_view_xml", lambda: xml_text):
        yield


def test_objects_format_returns_structured_json(mock_device):
    """Test that format=objects returns structured JSON."""
    result = tools.handle_get_view_tree_unified({"format": "objects"})
    data = json.loads(result[0].text)

    # Top-level keys
    assert "nodes" in data
    assert "screen" in data

    # Screen metadata
    screen = data["screen"]
    assert screen["width"] == 1080
    assert screen["height"] == 2400
    assert screen["density"] == 420
    assert screen["model"] == "Pixel 7"
    assert screen["sdk"] == 33

    # Nodes - should have 2 children (FrameLayout is full-screen, so skipped)
    nodes = data["nodes"]
    assert len(nodes) == 2

    # First node: Button
    btn = nodes[0]
    assert btn["type"] == "Button"
    assert btn["text"] == "Login"
    assert btn["contentDescription"] == "Login button"
    assert btn["resourceId"] == "com.app:id/login_btn"
    assert btn["clickable"] is True
    assert btn["bounds"]["x"] == 100
    assert btn["bounds"]["y"] == 100
    assert btn["bounds"]["width"] == 200
    assert btn["bounds"]["height"] == 100
    assert btn["bounds"]["centerX"] == 200
    assert btn["bounds"]["centerY"] == 150

    # Second node: EditText is inferred as "Input" type
    edit = nodes[1]
    assert edit["type"] == "Input"
    # Empty text is not included in the output (only truthy values)
    assert "text" not in edit
    # Hint is derived from role inference, not from XML attribute
    # In this test, the EditText has empty text so no hint is shown
    assert edit["resourceId"] == "com.app:id/email"
    assert edit["clickable"] is True
    assert edit["bounds"]["x"] == 100
    assert edit["bounds"]["y"] == 300
    assert edit["bounds"]["width"] == 800
    assert edit["bounds"]["height"] == 100


def test_objects_format_includes_virtual(mock_device):
    """Test that virtual flag is included when present."""
    # Add a virtual node to the mock XML
    vt.get_view_xml = lambda: """<hierarchy>
  <node class="android.widget.FrameLayout" bounds="[0,0][1080,2400]" clickable="false" enabled="true">
    <node class="android.widget.Button" bounds="[100,100][300,200]" clickable="true" enabled="true" text="Login" virtual="true"/>
  </node>
</hierarchy>"""

    result = tools.handle_get_view_tree_unified({"format": "objects"})
    data = json.loads(result[0].text)

    btn = data["nodes"][0]
    assert btn.get("virtual") is True


def test_objects_format_vs_markdown(mock_device):
    """Test that objects format contains same info as markdown but structured."""
    # Get both formats
    obj_result = tools.handle_get_view_tree_unified({"format": "objects"})
    md_result = tools.handle_get_view_tree_unified({"format": "markdown"})

    obj_data = json.loads(obj_result[0].text)
    md_text = md_result[0].text

    # Both should have the same node count (2)
    assert len(obj_data["nodes"]) == 2

    # Markdown should contain the same text (may have Screen Summary prefix)
    assert "Login" in md_text
    assert "com.app:id/login_btn" in md_text
    # The hint "Email" appears in the Input node
    assert "Email" in md_text or "Input" in md_text


def test_objects_format_default_is_markdown(mock_device):
    """Test that default format is still markdown (includes summary + tree)."""
    result = tools.handle_get_view_tree_unified({})  # No format specified
    text = result[0].text
    # Should include the view tree (starts with Screen Summary then View Tree)
    assert "## View Tree" in text
    assert "Login" in text


def test_objects_format_explicit_markdown(mock_device):
    """Test that explicit format=markdown works."""
    result = tools.handle_get_view_tree_unified({"format": "markdown"})
    text = result[0].text
    assert "## View Tree" in text
    assert "Login" in text


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
