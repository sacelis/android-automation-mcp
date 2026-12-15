"""Recovery context: real foreground activity and similar on-screen labels (#73)."""
from android_automation import recovery
from android_automation import device as dev
from android_automation import view_tree as vt

XML = """<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation="0">
<node text="" class="android.widget.FrameLayout" bounds="[0,0][1080,1920]">
<node text="New Bill" class="android.widget.Button" bounds="[0,0][540,200]" clickable="true"/>
<node text="Bills" class="android.widget.TextView" bounds="[0,200][540,400]"/>
<node text="" content-desc="Settings" class="android.widget.ImageButton" bounds="[540,0][1080,200]" clickable="true"/>
<node text="A" class="android.widget.TextView" bounds="[0,400][100,500]"/>
</node></hierarchy>"""


def test_similar_labels_ranks_substring_and_close_matches():
    assert recovery.similar_labels("New Bil", XML)[0] == "New Bill"
    assert "New Bill" in recovery.similar_labels("exact:Create New Bill", XML)
    assert recovery.similar_labels("Setings", XML) == ["Settings"]


def test_similar_labels_empty_when_nothing_close_or_exact_present():
    assert recovery.similar_labels("Checkout", XML) == []
    assert "Bills" not in recovery.similar_labels("Bills", XML)
    assert recovery.similar_labels("", XML) == []
    assert recovery.similar_labels("x", "not xml") == []


def test_build_recovery_context_fills_activity_and_similar(monkeypatch):
    monkeypatch.setattr(dev, "quick_activity", lambda: "com.example.app/.MainActivity")
    monkeypatch.setattr(vt, "get_view_xml", lambda: XML)
    import android_automation.tools as tools
    monkeypatch.setattr(tools, "handle_get_screen_description", lambda a: [])
    ctx = recovery.build_recovery_context("not found", "tap", "Nw Bill")
    d = ctx.to_dict()
    assert d["current_activity"] == "com.example.app/.MainActivity"
    assert d["similar_labels"][0] == "New Bill"


def test_similar_labels_key_absent_when_empty():
    d = recovery.RecoveryContext(failed_label="Zzz").to_dict()
    assert "similar_labels" not in d
