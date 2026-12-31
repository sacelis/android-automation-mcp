"""Optional `index` on label-targeting flow actions (choose one of several matches).

All tests are mocked: the view-tree XML, the device and sleep are patched, so
no device is needed.
"""
from __future__ import annotations

import pytest

from android_automation import device as dev
from android_automation import resolver
from android_automation.flows import actions, engine, parser
from android_automation.flows.errors import StepFailed
from android_automation.flows.models import FlowDef

EDIT = "android.widget.EditText"


def _node(text="", desc="", cls="android.widget.Button", clickable="true",
          bounds="[0,0][100,50]"):
    return (f"<node text='{text}' content-desc='{desc}' class='{cls}' "
            f"resource-id='' clickable='{clickable}' bounds='{bounds}'/>")


def xml(*nodes):
    return "<?xml version='1.0'?><hierarchy>" + "".join(nodes) + "</hierarchy>"


# Four "Buy" buttons. Reading order (top to bottom, then left to right) is
# A (50,125), B (250,125), C (50,425), D (50,725). The XML lists them out of order.
A = (50, 125)
B = (250, 125)
C = (50, 425)
D = (50, 725)
_BUY_XML = xml(
    _node("Buy", bounds="[0,700][100,750]"),      # D
    _node("Buy", bounds="[200,100][300,150]"),    # B
    _node("Buy", bounds="[0,100][100,150]"),      # A
    _node("Buy", bounds="[0,400][100,450]"),      # C
)


@pytest.fixture
def screen(monkeypatch):
    def set_xml(x):
        monkeypatch.setattr(resolver, "get_view_xml", lambda: x)
        monkeypatch.setattr(actions, "get_view_xml", lambda: x)
    return set_xml


@pytest.fixture
def taps(monkeypatch):
    """Record `input tap` commands; no real device, no settle sleep."""
    shells: list[str] = []

    class D:
        def shell(self, cmd, timeout=None):
            shells.append(cmd)

    monkeypatch.setattr(actions, "_device", lambda: D())
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    return shells


def _tap_xy(point):
    return f"input tap {point[0]} {point[1]}"


# -- (a) reading order ------------------------------------------------------

@pytest.mark.parametrize("index, point", [
    ("first", A), (1, A),
    ("last", D), (-1, D),
    (2, B), ("2", B),
    (-2, C),
    (3, C),
    (4, D),
])
def test_tap_index_follows_reading_order(screen, taps, index, point):
    screen(_BUY_XML)
    d = actions._tap_label("Buy", index=index)
    assert taps == [_tap_xy(point)]
    assert (d["x"], d["y"]) == point


def test_resolve_all_matches_is_in_reading_order(screen):
    screen(_BUY_XML)
    r = resolver.resolve("Buy", strict=True, index="last")
    assert [m["index"] for m in r.all_matches] == [1, 2, 3, 4]
    assert [(m["x"], m["y"]) for m in r.all_matches] == [A, B, C, D]
    assert r.found and (r.x, r.y) == D and not r.ambiguous


def test_tap_result_reports_normalized_index(screen, taps):
    screen(_BUY_XML)
    assert actions._tap_label("Buy", index="last")["index"] == -1
    assert actions._tap_label("Buy", index="2")["index"] == 2


# -- (b) out of range -------------------------------------------------------

def test_out_of_range_fails_with_match_count(screen, taps):
    screen(xml(_node("Pay", bounds="[0,0][100,50]"),
               _node("Pay", bounds="[0,100][100,150]")))
    with pytest.raises(StepFailed) as exc:
        actions._tap_label("Pay", index=3)
    assert str(exc.value) == "tap: 'Pay' index 3 out of range: only 2 match(es) on screen"
    assert taps == []


def test_out_of_range_resolver_flags(screen):
    screen(_BUY_XML)
    r = resolver.resolve("Buy", strict=True, index=5)
    assert r.out_of_range and not r.found
    assert r.matches == 4
    assert r.reason.startswith("index_out_of_range: index 5 requested but only 4 match(es)")


def test_out_of_range_for_no_match_is_not_found(screen, taps):
    screen(_BUY_XML)
    with pytest.raises(StepFailed, match="not found"):
        actions._tap_label("Nothing", index=1)


# -- (c) invalid values rejected by parser validation ----------------------

@pytest.mark.parametrize("bad", [0, True, 1.5, "0", "abc", "", "-0"])
def test_invalid_index_rejected_by_parser(bad):
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Buy", "index": bad}}])
    errors = parser.validate_flow(flow)
    assert len(errors) == 1
    assert errors[0].startswith("step[0]: invalid index")


def test_invalid_index_message_is_clear():
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Buy", "index": 0}}])
    (err,) = parser.validate_flow(flow)
    assert "'first', 'last' or a non-zero whole number" in err


def test_index_without_label_is_an_error():
    flow = FlowDef(name="t", steps=[{"tap": {"x": 1, "y": 2, "index": "first"}}])
    errors = parser.validate_flow(flow)
    assert errors == ["step[0]: index needs a label"]


def test_index_checked_for_each_indexed_action_and_fallbacks():
    steps = [
        {"long_press": {"label": "Buy", "index": 0}},
        {"set_text": {"label": "Qty", "value": "1", "index": "x"}},
        {"scroll_to": {"label": "Buy", "index": True}},
        {"tap_any": {"labels": ["Buy"], "index": 1.5}},
        {"capture": {"var": "v", "from": {"label": "Buy", "index": 0}}},
        {"tap": {"label": "Buy"}, "fallbacks": [
            {"type": "scroll_to", "label": "Buy", "index": 0},
            {"type": "tap_any", "labels": ["Buy"], "index": "abc"}]},
    ]
    errors = parser.validate_flow(FlowDef(name="t", steps=steps))
    assert len(errors) == 7
    assert errors[0].startswith("step[0]: invalid index")
    assert errors[4].startswith("step[4]: invalid index")
    assert errors[5].startswith("step[5].fallbacks[0]: invalid index")


def test_presence_conditions_do_not_take_index():
    # Unchanged: index is not a condition key, so it is not a valid assert/wait key.
    flow = FlowDef(name="t", steps=[{"wait_until": {"element": "Buy", "index": 2}}])
    assert parser.validate_flow(flow) == []  # passes the old checks, index is ignored
    assert "index" not in parser.CONDITION_KEYS


def test_templated_index_is_not_validated_here():
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Buy", "index": "${n}"}}])
    assert parser.validate_flow(flow) == []


def test_double_brace_index_is_a_validation_error():
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Buy", "index": "{{n}}"}}])
    errors = parser.validate_flow(flow)
    assert errors and "invalid index" in errors[0]


# -- (d) numeric string accepted --------------------------------------------

def test_numeric_string_is_valid_and_taps_second(screen, taps):
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Buy", "index": "2"}}])
    assert parser.validate_flow(flow) == []
    screen(_BUY_XML)
    actions._tap_label("Buy", index="2")
    assert taps == [_tap_xy(B)]


# -- (e) default without index ----------------------------------------------

def test_no_index_is_ambiguous_and_tap_fails(screen, taps):
    screen(_BUY_XML)
    r = resolver.resolve("Buy", strict=True)
    assert r.found and r.ambiguous and r.matches == 4
    with pytest.raises(StepFailed, match="ambiguous \\(4 matches\\)") as exc:
        actions._tap_label("Buy")
    assert "pass index" in str(exc.value)
    assert "1 at (50,125)" in str(exc.value)
    assert taps == []


def test_no_index_keeps_result_shape(screen, taps):
    screen(xml(_node("Pay", bounds="[0,0][100,50]")))
    d = actions._tap_label("Pay")
    assert "index" not in d and taps == [_tap_xy((50, 25))]


# -- (f) set_text with index ------------------------------------------------

@pytest.fixture
def typing(monkeypatch):
    """Mock the device and text entry; record what was typed."""
    typed = []
    monkeypatch.setattr(dev, "clear_focused_edittext", lambda *a, **k: None)
    monkeypatch.setattr(dev, "hide_keyboard", lambda *a, **k: {"method": "none"})

    def fake_enter(device, value, target=None, **kw):
        typed.append(value)
        return {"path": "shell", "verified": True, "note": None}
    monkeypatch.setattr(actions.te, "enter_text", fake_enter)
    return typed


def test_set_text_with_index_uses_resolve_text_field(screen, taps, typing, monkeypatch):
    calls = []
    real = resolver.resolve_text_field

    def spy(label, xml_str=None, strict=False, index=None):
        calls.append(index)
        return real(label, xml_str=xml_str, strict=strict, index=index)
    monkeypatch.setattr(actions.res, "resolve_text_field", spy)

    field_xml = xml(_node("", cls=EDIT, clickable="false", bounds="[0,100][200,150]",
                          desc="Qty"),
                    _node("", cls=EDIT, clickable="false", bounds="[0,400][200,450]",
                          desc="Qty"))
    screen(field_xml)
    d = actions._set_text("Qty", "5", index=2)
    assert calls == [2]
    assert taps == [_tap_xy((100, 425))]
    assert typing == ["5"]
    assert d["index"] == 2


def test_set_text_out_of_range(screen, taps, typing):
    screen(xml(_node("", cls=EDIT, clickable="false", bounds="[0,100][200,150]",
                     desc="Qty")))
    with pytest.raises(StepFailed, match="set_text: 'Qty' index 3 out of range: "
                                         "only 1 match"):
        actions._set_text("Qty", "5", index=3)
    assert taps == [] and typing == []


# -- tap_any skips a label with too few matches -----------------------------

def test_tap_any_skips_label_with_too_few_matches(screen, taps):
    screen(xml(_node("Buy", bounds="[0,0][100,50]"),
               _node("Buy", bounds="[0,100][100,150]"),
               _node("Pay", bounds="[0,200][100,250]"),
               _node("Pay", bounds="[0,300][100,350]"),
               _node("Pay", bounds="[0,400][100,450]")))
    d = actions._tap_any(["Buy", "Pay"], index=3)
    assert taps == [_tap_xy((50, 425))]
    assert d["label"] == "Pay" and d["tried"] == ["Buy", "Pay"] and d["index"] == 3


def test_tap_any_fails_when_no_label_has_enough(screen, taps):
    screen(xml(_node("Buy", bounds="[0,0][100,50]")))
    with pytest.raises(StepFailed, match="none of .* with index 2"):
        actions._tap_any(["Buy"], index=2)
    assert taps == []


# -- long_press and capture ---------------------------------------------------

def test_long_press_with_index(screen, taps):
    screen(_BUY_XML)
    d = actions._long_press("Buy", None, None, 500, index=-2)
    assert taps == ["input swipe 50 425 50 425 500"]
    assert d["index"] == -2


def test_long_press_index_without_label_fails(taps):
    with pytest.raises(StepFailed, match="needs a 'label'"):
        actions._long_press(None, 1, 2, index=1)


def test_capture_with_index(screen):
    screen(xml(_node("Total", clickable="false", bounds="[0,0][100,50]"),
               _node("Total", clickable="false", bounds="[0,200][100,250]", desc="")))
    d = actions._capture("v", "Total", index=2)
    assert d["var"] == "v" and d["index"] == 2


# -- scroll_to stops on out of range, without scrolling further -------------

def test_scroll_to_stops_when_out_of_range_on_first_screen(screen, monkeypatch):
    screen(xml(_node("Buy", bounds="[0,0][100,50]")))

    def no_scroll(**kw):
        raise AssertionError("must not scroll")
    monkeypatch.setattr(actions.analysis, "perform_scroll", no_scroll)
    monkeypatch.setattr(actions, "get_viewport", lambda: {})
    with pytest.raises(StepFailed, match="scroll_to: 'Buy' index 2 out of range: "
                                         "only 1 match"):
        actions._scroll_to("Buy", index=2)


def test_scroll_to_index_found_on_screen_taps_it(screen, taps, monkeypatch):
    screen(_BUY_XML)
    monkeypatch.setattr(actions.analysis, "perform_scroll", lambda **kw: {})
    d = actions._scroll_to("Buy", index="last", tap=True)
    assert taps == [_tap_xy(D)] and d["tapped"] and d["scrolls"] == 0


# -- (g) one flow step end to end through the engine ------------------------

def test_flow_tap_with_index_taps_chosen_coordinates(screen, taps, tmp_path):
    screen(_BUY_XML)
    flow = FlowDef(name="t", steps=[
        {"tap": {"label": "Buy", "index": "last"}, "self_heal": False}])
    r = engine.run_flow(flow, artifacts_dir=tmp_path)
    assert r.ok and taps == [_tap_xy(D)]
    assert r.steps[0].detail == "tapped 'Buy' (index -1) at (50,725)"


def test_flow_tap_without_index_fails_ambiguous(screen, taps, tmp_path):
    screen(_BUY_XML)
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Buy"}, "self_heal": False}])
    r = engine.run_flow(flow, artifacts_dir=tmp_path)
    assert not r.ok and taps == []


def test_flow_invalid_index_value_fails_step(screen, taps, tmp_path):
    screen(_BUY_XML)
    flow = FlowDef(name="t", steps=[
        {"tap": {"label": "Buy", "index": "abc"}, "self_heal": False}])
    r = engine.run_flow(flow, artifacts_dir=tmp_path)
    assert not r.ok and taps == []


def test_describe_step_includes_index():
    assert engine._describe_step({"tap": {"label": "Buy", "index": "last"}}) \
        == "tap label=Buy index=last"
    assert engine._describe_step({"capture": {"var": "v", "from": {"label": "Total",
                                                                   "index": 2}}}) \
        == "capture index=2"
    assert engine._describe_step({"tap": {"label": "Buy"}}) == "tap label=Buy"
