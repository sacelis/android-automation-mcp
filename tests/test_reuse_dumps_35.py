"""Interaction handlers share their UI dumps with the diff (#35)."""

from __future__ import annotations

import json

import pytest

import payload_screens as screens
from android_automation import analysis, resolver, tools, ui_diff, view_tree
from android_automation import device as dev
from android_automation import window as win

LIST = "[0,200][1080,2000]"
NO_WINDOWS = {"windows": [], "hasDialog": False}


def _screen(first: int, title: str = "Items") -> str:
    rows = "".join(
        screens.node("widget.Button", f"[0,{200 + i * 200}][1080,{380 + i * 200}]",
                     text=f"Item {first + i}", clickable=True)
        for i in range(5))
    listing = screens.node("widget.ScrollView", LIST, inner=rows, scrollable=True)
    # A wrapper the collapse removes, so the raw and collapsed trees differ.
    wrapper = screens.node("widget.FrameLayout", "[0,190][1080,2010]", inner=listing)
    head = screens.node("widget.TextView", "[0,100][600,180]", text=title)
    return screens._hierarchy(head + wrapper)


class Phone:
    serial = "fake"

    def __init__(self):
        self.screen, self.after = _screen(1), _screen(3, "More")
        self.activity, self.next_activity = "app/.A", "app/.A"
        self.dumps = 0
        self.fail_dumps: set = set()
        self.commands: list = []

    def dump(self):
        self.dumps += 1
        if self.dumps in self.fail_dumps:
            raise RuntimeError("dump failed")
        return self.screen

    def shell(self, command, timeout=None):
        self.commands.append(command)
        if command.startswith(("input tap", "input swipe")):
            self.screen, self.activity = self.after, self.next_activity
        return ""


@pytest.fixture
def phone(monkeypatch):
    p = Phone()
    for mod in (view_tree, analysis, resolver):
        monkeypatch.setattr(mod, "get_view_xml", lambda: p.dump())
    for mod in (dev, analysis):
        monkeypatch.setattr(mod, "get_device", lambda *a, **k: p)
    monkeypatch.setattr(analysis, "get_viewport",
                        lambda: {"x": 0, "y": 0, "w": 1080, "h": 2400})
    monkeypatch.setattr(win, "get_window_info", lambda: dict(NO_WINDOWS))
    monkeypatch.setattr(dev, "quick_activity", lambda: p.activity)
    monkeypatch.setattr(analysis.time, "sleep", lambda s: None)
    dev.forget_activity()
    ui_diff.invalidate()
    yield p
    dev.forget_activity()
    ui_diff.invalidate()


def _old_diff(before_raw, after_raw, activity="app/.A", after_activity="app/.A"):
    """The diff as rendered from two collapsed dumps (the pre-reuse path)."""
    def snap(raw, act):
        return ui_diff.build_snapshot(view_tree.collapse_view_xml(raw), dict(NO_WINDOWS), act)
    return ui_diff.render(snap(before_raw, activity), snap(after_raw, after_activity))


def _diff_of(out):
    return out[0].text[out[0].text.index("## UI diff"):]


def _warm(phone):
    ui_diff.snapshot()
    phone.dumps = 0


HANDLERS = {
    "tap_text": lambda **kw: tools.handle_tap_text({"label": "Item 2", **kw}),
    "tap_any": lambda **kw: tools.handle_tap_any({"labels": ["Nope", "Item 2"], **kw}),
    "scroll": lambda **kw: tools.handle_scroll({**kw}),
    "scroll_in": lambda **kw: tools.handle_scroll({"container": LIST, **kw}),
}


@pytest.mark.parametrize("name,cold,warm", [
    ("tap_text", 2, 2), ("tap_any", 2, 2), ("scroll", 2, 1), ("scroll_in", 2, 2),
])
@pytest.mark.parametrize("is_warm", [False, True], ids=["cold", "warm"])
@pytest.mark.parametrize("title", ["More", "Items"], ids=["new-title", "same-title"])
def test_dump_count_and_identical_diff(phone, name, cold, warm, is_warm, title):
    phone.after = _screen(3 if title == "More" else 2, title)
    before, after = phone.screen, phone.after
    assert view_tree.collapse_view_xml(before) != before
    if is_warm:
        _warm(phone)
    out = HANDLERS[name]()
    assert phone.dumps == (warm if is_warm else cold)
    assert _diff_of(out) == _old_diff(before, after)


@pytest.mark.parametrize("name,dumps", [
    ("tap_text", 1), ("tap_any", 2), ("scroll", 2), ("scroll_in", 2),
])
def test_without_diff_dump_counts_are_unchanged(phone, name, dumps):
    out = HANDLERS[name](diff=False)
    assert phone.dumps == dumps
    assert "## UI diff" not in out[0].text


@pytest.mark.parametrize("name", list(HANDLERS))
def test_after_state_is_cached_for_the_next_action(phone, name):
    HANDLERS[name]()
    snap = ui_diff.cached()
    assert snap["xml"] == view_tree.collapse_view_xml(phone.after)


@pytest.mark.parametrize("name", list(HANDLERS))
def test_activity_change_is_seen_despite_the_activity_cache(phone, name):
    phone.next_activity = "app/.B"
    out = HANDLERS[name]()
    assert "app/.A → app/.B" in out[0].text


@pytest.mark.parametrize("name,dumps", [
    ("tap_text", 2), ("tap_any", 2), ("scroll", 2), ("scroll_in", 2),
])
def test_diff_fresh_ignores_the_cache(phone, name, dumps):
    stale = ui_diff.build_snapshot(view_tree.collapse_view_xml(_screen(40, "Stale")),
                                   dict(NO_WINDOWS), "app/.A")
    ui_diff.remember(stale)
    before, after = phone.screen, phone.after
    out = HANDLERS[name](diff_fresh=True)
    assert phone.dumps == dumps
    assert _diff_of(out) == _old_diff(before, after)


@pytest.mark.parametrize("name", ["tap_text", "tap_any"])
def test_lookup_tree_wins_over_an_older_cached_snapshot(phone, name):
    ui_diff.remember(ui_diff.build_snapshot(
        view_tree.collapse_view_xml(_screen(40, "Stale")), dict(NO_WINDOWS), "app/.A"))
    before, after = phone.screen, phone.after
    out = HANDLERS[name]()
    assert _diff_of(out) == _old_diff(before, after)


def test_cached_tree_is_not_used_to_judge_movement_in_a_container(phone):
    """The list changed by itself and is now at its end: the swipe moves nothing."""
    _warm(phone)  # caches items 1-5
    phone.screen = phone.after = _screen(8)
    out = tools.handle_scroll({"container": LIST})
    result = json.loads(out[0].text.split("\n\n## UI diff")[0])
    assert result["contentMoved"] is False
    assert result["canScrollMore"]["down"] is False


@pytest.mark.parametrize("cold", [True, False], ids=["cold", "warm"])
def test_content_moved_in_a_container(phone, cold):
    if not cold:
        _warm(phone)
    out = tools.handle_scroll({"container": LIST})
    result = json.loads(out[0].text.split("\n\n## UI diff")[0])
    assert result["contentMoved"] is True


def test_scroll_dumps_again_when_the_post_swipe_dump_failed(phone):
    _warm(phone)
    phone.fail_dumps = {1}
    before, after = phone.screen, phone.after
    out = tools.handle_scroll({})
    assert phone.dumps == 2
    assert "post-scroll tree analysis failed" in out[0].text
    assert _diff_of(out) == _old_diff(before, after)


def test_scroll_error_still_diffs(phone):
    out = tools.handle_scroll({"container": "bad"})
    assert "Invalid container bounds" in out[0].text
    assert phone.dumps == 2  # before and after, no swipe
    assert "no visible changes" in out[0].text


def test_tap_text_failed_lookup_takes_one_dump(phone):
    out = tools.handle_tap_text({"label": "Nope"})
    assert json.loads(out[0].text)["status"] == "not_found"
    assert phone.dumps == 1
    assert phone.commands == []


def test_tap_text_recovers_when_the_first_dump_fails(phone):
    phone.fail_dumps = {1}
    before, after = phone.screen, phone.after
    out = tools.handle_tap_text({"label": "Item 2"})
    assert '"tapped"' in out[0].text
    assert _diff_of(out) == _old_diff(before, after)


def test_tap_any_nothing_found(phone):
    out = tools.handle_tap_any({"labels": ["Nope", "Nada", "Nil"]})
    assert '"not_found"' in out[0].text
    assert "no visible changes" in out[0].text
    assert phone.dumps == 2
