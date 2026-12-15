import os
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from android_automation import ui_diff
from android_automation.view_tree import build_ui_tree


def _snap(html: str, has_dialog=False, activity="com.example/.Main"):
    root = ET.fromstring(html)
    tree = build_ui_tree(root)
    nodes = [n for n in ui_diff._flatten(tree) if not n.virtual]
    return {
        "tree": tree, "nodes": nodes,
        "window_info": {"hasDialog": has_dialog, "windows": []},
        "activity": activity, "has_dialog": has_dialog,
    }


def _hierarchy(*inner: str) -> str:
    body = "".join(inner)
    return (
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>"
        "<hierarchy rotation='0'>"
        "<node index='0' text='' resource-id='' class='android.widget.FrameLayout' package='p' "
        "content-desc='' checkable='false' checked='false' clickable='false' enabled='true' "
        "focusable='false' focused='false' scrollable='false' long-clickable='false' password='false' "
        "selected='false' bounds='[0,0][1080,2104]'>" + body + "</node></hierarchy>"
    )


def _text(t, b, cls="android.widget.TextView", **kw):
    attrs = {
        "index": "0", "text": t, "resource-id": "", "class": cls, "package": "p",
        "content-desc": "", "checkable": "false", "checked": "false", "clickable": "false",
        "enabled": "true", "focusable": "false", "focused": "false", "scrollable": "false",
        "long-clickable": "false", "password": "false", "selected": "false", "bounds": b,
    }
    attrs.update({k.replace("_", "-"): str(v) for k, v in kw.items()})
    return "<node %s/>" % " ".join(f"{k}='{v}'" for k, v in attrs.items())


def _checked_toggle(b):
    return _text("", b, cls="android.view.View", checkable="true", checked="false",
                 content_desc="To Go")


def test_empty_diff():
    before = _snap(_hierarchy(_text("Hola", "[0,0][100,50]")))
    after = _snap(_hierarchy(_text("Hola", "[0,0][100,50]")))
    c = ui_diff.diff(before, after)
    assert c["added"] == []
    assert c["removed"] == []
    assert c["modified"] == []
    assert "dialog" not in c


def test_added_and_removed():
    before = _snap(_hierarchy(_text("Old", "[0,0][100,50]")))
    after = _snap(_hierarchy(_text("Old", "[0,0][100,50]"), _text("New field", "[0,100][200,150]")))
    c = ui_diff.diff(before, after)
    assert [n.text for n in c["added"]] == ["New field"]
    assert c["removed"] == []

    before2 = _snap(_hierarchy(_text("Old", "[0,0][100,50]"), _text("Doomed", "[0,100][200,150]")))
    after2 = _snap(_hierarchy(_text("Old", "[0,0][100,50]")))
    c2 = ui_diff.diff(before2, after2)
    assert [n.text for n in c2["removed"]] == ["Doomed"]
    assert c2["added"] == []


def test_text_change_is_modified():
    before = _snap(_hierarchy(_text("Tap to add client", "[0,0][100,50]")))
    after = _snap(_hierarchy(_text("Juan Perez", "[0,0][100,50]")))
    c = ui_diff.diff(before, after)
    assert c["added"] == [] and c["removed"] == []
    assert len(c["modified"]) == 1
    m = c["modified"][0]
    assert m["diffs"]["text"] == ("Tap to add client", "Juan Perez")


def test_checked_flip_is_modified():
    before = _snap(_hierarchy(_checked_toggle("[0,0][100,50]")))
    after = _snap(_hierarchy(_text("", "[0,0][100,50]", cls="android.view.View",
                                   checkable="true", checked="true", content_desc="To Go")))
    c = ui_diff.diff(before, after)
    assert c["added"] == [] and c["removed"] == []
    assert len(c["modified"]) == 1
    assert c["modified"][0]["diffs"]["checked"] == (False, True)


def test_dialog_transition():
    before = _snap(_hierarchy(_text("Base", "[0,0][100,50]")))
    after = _snap(_hierarchy(_text("Base", "[0,0][100,50]"), _text("Dialog", "[0,0][100,50]")),
                  has_dialog=True)
    c = ui_diff.diff(before, after)
    assert c["dialog"] == "opened"


def test_activity_change():
    before = _snap(_hierarchy(_text("A", "[0,0][100,50]")), activity="com.example/.Main")
    after = _snap(_hierarchy(_text("A", "[0,0][100,50]")), activity="com.example/.Second")
    c = ui_diff.diff(before, after)
    assert c["activity"] == ("com.example/.Main", "com.example/.Second")


def test_same_text_same_sig_no_noise():
    # Two identical-text items that persist — must not be reported as add/remove.
    before = _snap(_hierarchy(
        _text("x10 piezas", "[0,0][100,50]"), _text("x10 piezas", "[0,200][100,250]")))
    after = _snap(_hierarchy(
        _text("x10 piezas", "[0,0][100,50]"), _text("x10 piezas", "[0,200][100,250]")))
    c = ui_diff.diff(before, after)
    assert c["added"] == [] and c["removed"] == [] and c["modified"] == []


def test_render_contains_sections():
    before = _snap(_hierarchy(_text("Old", "[0,0][100,50]"), _checked_toggle("[0,60][100,110]")))
    after = _snap(_hierarchy(_text("New", "[0,0][100,50]"), _text("Added", "[0,120][100,170]"),
                             _text("", "[0,60][100,110]", cls="android.view.View",
                                   checkable="true", checked="true", content_desc="To Go")))
    rendered = ui_diff.render(before, after)
    assert "after:" in rendered
    assert "**+ added (1)**" in rendered
    assert "**~ modified (2)**" in rendered
    assert '"Old" → "New"' in rendered
    assert "checked: false → true" in rendered
    assert "elements:" in rendered


def test_render_no_changes():
    before = _snap(_hierarchy(_text("Same", "[0,0][100,50]")))
    after = _snap(_hierarchy(_text("Same", "[0,0][100,50]")))
    rendered = ui_diff.render(before, after)
    assert "no visible changes" in rendered


def _screen(title, *body, activity="com.example/.Main"):
    """An app bar, some content and a bottom navigation bar (2104 px high)."""
    nav = [_text(t, f"[{i * 360},1960][{(i + 1) * 360},2104]") for i, t in enumerate(("Home", "Cart", "Me"))]
    rows = [_text(t, f"[0,{400 + i * 100}][1080,{480 + i * 100}]") for i, t in enumerate(body)]
    return _snap(_hierarchy(_text(title, "[0,100][600,220]"), *rows, *nav), activity=activity)


def test_screen_label_new_screen_despite_persistent_chrome():
    before = _screen("Menu", "Coffee", "Tea")
    after = _screen("Profile", "Email", "Sign out")
    assert ui_diff.screen_change(before, after) == "new screen"
    assert "- **screen**: new screen" in ui_diff.render(before, after)


def test_screen_label_update():
    before = _screen("Menu", "Coffee", "Tea", "Total: 0")
    after = _screen("Menu", "Coffee", "Tea", "Total: 1", "Added")
    assert "- **screen**: update" in ui_diff.render(before, after)
    # one changed value is not a new screen, however little else there is
    assert ui_diff.screen_change(_screen("T", "1"), _screen("T", "2")) == "update"


def test_screen_label_activity_change_and_no_change():
    before = _screen("Menu", "Coffee")
    other = _screen("Menu", "Coffee", activity="com.example/.Other")
    assert ui_diff.screen_change(before, other) == "new screen"
    assert "**screen**" not in ui_diff.render(before, _screen("Menu", "Coffee"))
