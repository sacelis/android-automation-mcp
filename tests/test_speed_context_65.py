"""Speed and context quick wins (#65).

Fakes only: no device, no emulator. Device reads (UI tree dumps, viewport,
shell) are replaced by in-memory fakes that count calls, so the tests can
assert how many reads a path makes, not just what it returns.
"""

from __future__ import annotations

import json

from android_automation import analysis, device as dev, payload, recovery, server, view_tree, window
from android_automation.flows import actions


VIEWPORT = {"x": 0, "y": 0, "w": 1080, "h": 1920}


class FakeDevice:
    """Records shell commands. An `input swipe` advances the fake screen."""

    def __init__(self, screen: int = 0):
        self.commands: list[str] = []
        self.screen = screen

    def shell(self, cmd: str, timeout=None) -> str:
        self.commands.append(cmd)
        if cmd.startswith("input swipe"):
            self.screen += 1
        return ""

    def keyevents(self) -> int:
        return sum(c.split().count("67") for c in self.commands
                   if c.startswith("input keyevent "))


def _list_screen(n_items: int) -> str:
    """A scrollable list holding items 'Item 0' .. 'Item n-1'."""
    rows = "".join(
        f'<node index="{i}" text="Item {i}" class="android.widget.TextView" '
        f'clickable="false" bounds="[0,{200 + i * 100}][1080,{280 + i * 100}]"/>'
        for i in range(n_items)
    )
    return (
        '<hierarchy rotation="0">'
        '<node index="0" class="android.widget.FrameLayout" clickable="false" '
        'bounds="[0,0][1080,1920]">'
        '<node index="0" class="android.widget.ScrollView" scrollable="true" '
        'clickable="false" bounds="[0,200][1080,1800]">'
        f"{rows}</node></node></hierarchy>"
    )


def _edit_screen(text: str, focused: bool) -> str:
    return (
        '<hierarchy rotation="0">'
        '<node index="0" class="android.widget.FrameLayout" clickable="false" '
        'bounds="[0,0][1080,1920]">'
        f'<node index="0" class="android.widget.EditText" text="{text}" content-desc="Email" '
        f'focused="{"true" if focused else "false"}" clickable="true" '
        'bounds="[100,400][900,500]"/>'
        "</node></hierarchy>"
    )


def _queue_dump(monkeypatch, targets: list, trees: list[str]) -> list[int]:
    """Patch get_view_xml in each module; return a counter list (index 0)."""
    calls = [0]
    queue = list(trees)

    def fake_dump(*_a, **_k):
        calls[0] += 1
        return queue.pop(0) if len(queue) > 1 else queue[0]

    for mod in targets:
        monkeypatch.setattr(mod, "get_view_xml", fake_dump)
    return calls


# ── 1. serial description ────────────────────────────────────────────────


def test_serial_description_is_short_and_present_on_every_tool():
    defs = server._apply_surface(server._build_tool_defs(), "full")
    carriers = [d for d in defs if "serial" in (d.inputSchema.get("properties") or {})]
    assert len(carriers) >= 40
    desc = server._SERIAL_PROP["description"]
    assert desc == "Device serial. Optional when the session holds a device; required otherwise."
    assert len(desc) < 100
    for d in carriers:
        prop = d.inputSchema["properties"]["serial"]
        assert prop["type"] == "string"
        assert "description" in prop


# ── 2. recovery UI summary line cap ──────────────────────────────────────


def test_recovery_summary_caps_each_label_line_at_80_chars():
    long_label = "L" * 300
    xml = (
        '<hierarchy><node class="android.widget.TextView" text="' + long_label + '" '
        'clickable="false" bounds="[0,0][10,10]"/></hierarchy>'
    )
    out = recovery._summarize_ui_tree(xml)
    line = out.splitlines()[0]
    assert len(line) == 80
    assert line.endswith("…")
    assert line.startswith("- LLLL")


def test_recovery_summary_keeps_line_count():
    xml = "<hierarchy>" + "".join(
        f'<node class="android.widget.TextView" text="Row {i} {"x" * 120}" '
        f'clickable="false" bounds="[0,{i}][10,{i + 1}]"/>'
        for i in range(40)
    ) + "</hierarchy>"
    lines = recovery._summarize_ui_tree(xml).splitlines()
    assert len(lines) == 31  # 30 labelled lines, then the truncation marker
    assert lines[-1] == "  ... (truncated)"
    assert all(len(line) <= 80 for line in lines[:30])


# ── 3. JSON-safe cap for flow results ────────────────────────────────────


def _flow_result(n_steps: int) -> dict:
    return {
        "name": "checkout",
        "status": "failed",
        "ok": False,
        "failure": {"index": n_steps - 1, "path": f"steps[{n_steps - 1}]"},
        "steps": [{"index": i, "status": "passed", "detail": "d" * 200} for i in range(n_steps)],
        "recovery_context": {"run_id": "run-1", "vars": {"total": "12"}},
    }


def test_flow_result_over_cap_stays_valid_json_and_keeps_recovery_context():
    data = _flow_result(80)
    text = json.dumps(data)
    cap = payload.cap_text(text, limit=4000, tool="run_flow")

    assert cap.truncated is True
    assert cap.kept_bytes <= 4000
    out = json.loads(cap.text)  # must not raise
    assert out["truncated"] is True
    assert out["steps_omitted"] == 80 - len(out["steps"])
    assert 0 < len(out["steps"]) < 80
    assert out["steps"] == data["steps"][: len(out["steps"])]  # a prefix, in order
    assert out["recovery_context"] == data["recovery_context"]
    assert out["status"] == "failed"
    assert out["ok"] is False
    assert out["failure"] == data["failure"]


def test_flow_result_under_cap_is_untouched():
    text = json.dumps(_flow_result(3))
    cap = payload.cap_text(text, limit=12_000)
    assert cap.truncated is False
    assert cap.text == text


def test_non_json_text_keeps_the_footer_cut():
    text = "line\n" * 5000
    cap = payload.cap_text(text, limit=2000, tool="search_logcat")
    assert cap.truncated is True
    assert "… truncated" in cap.text
    assert "search_logcat" in cap.text


# ── 5 and 6. scroll_to reuses trees and reads the viewport once ──────────


def _scroll_env(monkeypatch, device: FakeDevice, items_per_screen: int = 3):
    """Screen s shows items 0 .. (s+1)*items_per_screen - 1, so 'Item 10'
    appears on the third screen. Returns the dump and viewport counters."""
    def screen_xml():
        n = (device.screen + 1) * items_per_screen
        return _list_screen(n)

    dumps = [0]

    def fake_dump(*_a, **_k):
        dumps[0] += 1
        return screen_xml()

    viewport_calls = [0]

    def fake_viewport():
        viewport_calls[0] += 1
        return dict(VIEWPORT)

    monkeypatch.setattr(analysis, "get_device", lambda *a, **k: device)
    monkeypatch.setattr(analysis, "get_view_xml", fake_dump)
    monkeypatch.setattr(actions, "get_view_xml", fake_dump)
    monkeypatch.setattr(analysis, "get_viewport", fake_viewport)
    monkeypatch.setattr(actions, "get_viewport", fake_viewport)
    monkeypatch.setattr(analysis.time, "sleep", lambda *_: None)
    return dumps, viewport_calls


def test_scroll_to_reuses_trees_and_reads_viewport_once(monkeypatch):
    device = FakeDevice()
    dumps, viewport_calls = _scroll_env(monkeypatch, device)

    result = actions._scroll_to("exact:Item 10", direction="down", max_scrolls=8)

    assert result["label"] == "exact:Item 10"
    assert result["scrolls"] == 3
    assert device.screen == 3
    # Viewport: one read for the whole scroll_to call, not one per swipe.
    assert viewport_calls[0] == 1
    # Dumps: 1 for the first lookup, then 1 post-swipe tree per swipe that the
    # next lookup and the next swipe both reuse. Before #65 this was 10.
    assert dumps[0] == 4


def test_scroll_to_stops_after_two_swipes_that_move_nothing(monkeypatch):
    """End of list: the flow scroll_to reads canScrollMore/contentMoved (it used
    to read a key perform_scroll never returns, and stopped after one swipe)."""
    device = FakeDevice()
    _scroll_env(monkeypatch, device)
    calls = [0]

    def stuck(**kw):
        calls[0] += 1
        kw["post_xml_out"].append(kw["pre_xml"])  # the same tree: nothing moved
        return {"scrolled": True, "canScrollMore": {"down": False}, "contentMoved": False}

    monkeypatch.setattr(analysis, "perform_scroll", stuck)
    import pytest
    from android_automation.flows.errors import StepFailed
    with pytest.raises(StepFailed, match="reached_end=True"):
        actions._scroll_to("exact:Never there", direction="down", max_scrolls=8)
    assert calls[0] == 2


def test_scroll_to_keeps_going_while_content_moves(monkeypatch):
    device = FakeDevice()
    _scroll_env(monkeypatch, device)
    calls = [0]

    def moving(**kw):
        calls[0] += 1
        kw["post_xml_out"].append(_list_screen(3 + calls[0]))  # a new tree each swipe
        return {"scrolled": True, "canScrollMore": {"down": False}, "contentMoved": False}

    monkeypatch.setattr(analysis, "perform_scroll", moving)
    import pytest
    from android_automation.flows.errors import StepFailed
    with pytest.raises(StepFailed, match="reached_end=False"):
        actions._scroll_to("exact:Never there", direction="down", max_scrolls=5)
    assert calls[0] == 5


def test_scroll_to_found_without_scrolling_reads_no_viewport(monkeypatch):
    device = FakeDevice(screen=5)  # already shows far more than the target
    dumps, viewport_calls = _scroll_env(monkeypatch, device)
    result = actions._scroll_to("exact:Item 0", direction="down")
    assert result["scrolls"] == 0
    assert viewport_calls[0] == 0
    assert dumps[0] == 1


def test_perform_scroll_uses_given_pre_xml_and_viewport(monkeypatch):
    device = FakeDevice()
    dumps, viewport_calls = _scroll_env(monkeypatch, device)
    post: list = []
    pre = _list_screen(3)
    out = analysis.perform_scroll(direction="down", pre_xml=pre, viewport=dict(VIEWPORT),
                                  post_xml_out=post)
    assert out["scrolled"] is True
    assert viewport_calls[0] == 0  # given viewport, no read
    assert dumps[0] == 1           # only the post-swipe tree
    assert post == [_list_screen(6)]


def test_perform_scroll_defaults_are_unchanged(monkeypatch):
    device = FakeDevice()
    dumps, viewport_calls = _scroll_env(monkeypatch, device)
    out = analysis.perform_scroll(direction="down")
    assert out["scrolled"] is True
    assert viewport_calls[0] == 1  # read as before
    assert dumps[0] == 2           # pre and post, as before


# ── 8. set_text clear reads the field from the tree it already has ──────


def test_clear_focused_edittext_reads_field_by_bounds_from_given_xml(monkeypatch):
    device = FakeDevice()
    before = _edit_screen("abc", focused=False)  # focus flag is stale before the tap
    after = _edit_screen("", focused=True)
    calls = _queue_dump(monkeypatch, [view_tree], [after])

    cleared = dev.clear_focused_edittext(device, xml=before, bounds="[100,400][900,500]")

    assert cleared == "abc"
    assert device.keyevents() == len("abc") + 1
    assert calls[0] == 1  # only the residue check dumps


def test_clear_focused_edittext_falls_back_to_dump_when_field_missing(monkeypatch):
    device = FakeDevice()
    before = _edit_screen("abc", focused=False)
    focused_abc = _edit_screen("abc", focused=True)
    after = _edit_screen("", focused=True)
    calls = _queue_dump(monkeypatch, [view_tree], [focused_abc, after])

    cleared = dev.clear_focused_edittext(device, xml=before, bounds="[0,0][5,5]")

    assert cleared == "abc"
    assert calls[0] == 2  # focused lookup dump, then residue check, as before


def test_clear_focused_edittext_without_xml_is_unchanged(monkeypatch):
    device = FakeDevice()
    focused_abc = _edit_screen("abc", focused=True)
    after = _edit_screen("", focused=True)
    calls = _queue_dump(monkeypatch, [view_tree], [focused_abc, after])

    assert dev.clear_focused_edittext(device) == "abc"
    assert calls[0] == 2


def test_flow_set_text_passes_its_lookup_tree_to_the_clear(monkeypatch):
    device = FakeDevice()
    before = _edit_screen("old", focused=False)
    after = _edit_screen("", focused=True)
    calls = _queue_dump(monkeypatch, [actions, view_tree], [before, after])
    monkeypatch.setattr(actions, "_device", lambda: device)
    monkeypatch.setattr(actions.time, "sleep", lambda *_: None)
    monkeypatch.setattr(actions.te, "enter_text",
                        lambda dvc, value, **kw: {"path": "input_text", "verified": True,
                                                  "note": ""})

    out = actions._set_text("exact:Email", "a@b.c", hide_keyboard=False)

    assert out["verified"] is True
    assert device.keyevents() == len("old") + 1
    # Only the lookup dump: the clear reuses its tree, and leftovers are left to
    # the read-back after typing (faked here).
    assert calls[0] == 1


# ── 7. keyboard polling passes the device into the window lookup ─────────


def test_get_window_info_uses_the_given_device(monkeypatch):
    device = FakeDevice()

    def no_lookup():
        raise AssertionError("get_device must not run when a device is passed")

    monkeypatch.setattr(window, "get_device", no_lookup)
    info = window.get_window_info(device)
    assert "error" not in info
    assert device.commands == ["dumpsys window windows"]
    assert dev.is_keyboard_visible(device) is False
    assert device.commands[-1] == "dumpsys window windows"
