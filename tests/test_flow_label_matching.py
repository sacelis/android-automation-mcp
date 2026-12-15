"""Strict label matching + unreadable-tree handling for flows (#35)."""
from __future__ import annotations

import pytest

from android_automation import resolver
from android_automation.flows import actions, assertions, engine
from android_automation.flows.models import FlowDef
from android_automation.flows.errors import ScreenUnreadable, StepFailed


def _node(text="", desc="", cls="android.widget.TextView", clickable="false",
          bounds="[0,0][100,50]", rid=""):
    return (f"<node text='{text}' content-desc='{desc}' class='{cls}' "
            f"resource-id='{rid}' clickable='{clickable}' bounds='{bounds}'/>")


def xml(*nodes):
    return "<?xml version='1.0'?><hierarchy>" + "".join(nodes) + "</hierarchy>"


@pytest.fixture
def screen(monkeypatch):
    def set_xml(x):
        monkeypatch.setattr(resolver, "get_view_xml", lambda: x)
    return set_xml


@pytest.fixture
def dead(monkeypatch):
    def boom():
        raise RuntimeError("device offline")
    monkeypatch.setattr(resolver, "get_view_xml", boom)
    from android_automation import view_tree
    monkeypatch.setattr(view_tree, "get_view_xml_collapsed", boom)


def ev(cond):
    return assertions.evaluate_condition(cond, None)


# -- exact matching ---------------------------------------------------------

def test_element_does_not_match_longer_text(screen):
    screen(xml(_node("Tasks")))
    assert ev({"element": "Task"})[0] is False
    assert ev({"element": "ask"})[0] is False
    assert ev({"element": "Tasks"})[0] is True


def test_case_sensitive_and_trimmed(screen):
    screen(xml(_node("  Tasks  ")))
    assert ev({"element": "Tasks"})[0] is True
    assert ev({"element": " Tasks "})[0] is True
    assert ev({"element": "tasks"})[0] is False


def test_not_element_does_not_confuse_substring(screen):
    screen(xml(_node("Office")))
    assert ev({"not_element": "Offic"})[0] is True
    assert ev({"not_element": "Office"})[0] is False


def test_content_desc_exact(screen):
    screen(xml(_node(desc="Open menu")))
    assert ev({"element": "Open menu"})[0] is True
    assert ev({"element": "Open"})[0] is False


def test_resource_id_not_matched_in_flows(screen):
    screen(xml(_node("x", rid="com.a:id/save")))
    assert ev({"element": "save"})[0] is False


def test_legacy_resolver_still_substring():
    r = resolver.resolve("task", xml_str=xml(_node("Tasks", clickable="true")))
    assert r.found


def test_tap_task_does_not_hit_tasks(screen, monkeypatch):
    screen(xml(_node("Tasks", clickable="true")))
    monkeypatch.setattr(actions, "_device", lambda: pytest.fail("must not tap"))
    with pytest.raises(StepFailed, match="not found"):
        actions._tap_label("Task")


def test_tap_exact_taps(screen, monkeypatch):
    shells = []
    class D:
        def shell(self, cmd, timeout=None): shells.append(cmd)
    screen(xml(_node("Tasks", clickable="true", bounds="[0,0][100,50]")))
    monkeypatch.setattr(actions, "_device", lambda: D())
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    actions._tap_label("Tasks")
    assert shells == ["input tap 50 25"]


# -- explicit partial matching ---------------------------------------------

def test_contains_prefix(screen):
    screen(xml(_node("Tasks")))
    assert ev({"element": "contains:Task"})[0] is True
    assert ev({"element": "contains:task"})[0] is False  # case-sensitive
    assert ev({"not_element": "contains:Task"})[0] is False


def test_regex_prefix_and_exact_prefix(screen):
    screen(xml(_node("Tasks 12")))
    assert ev({"element": r"regex:^Tasks \d+$"})[0] is True
    assert ev({"element": "regex:^Zed"})[0] is False
    assert ev({"element": "exact:Tasks 12"})[0] is True
    assert ev({"element": "exact:Tasks"})[0] is False


def test_invalid_regex_does_not_crash(screen):
    screen(xml(_node("A")))
    assert ev({"element": "regex:("})[0] is False


# -- ambiguity --------------------------------------------------------------

def test_text_beats_desc_and_ambiguity_fails_tap(screen, monkeypatch):
    screen(xml(_node("Add", clickable="true", bounds="[0,0][10,10]"),
               _node("Add", clickable="true", bounds="[0,20][10,30]")))
    monkeypatch.setattr(actions, "_device", lambda: pytest.fail("must not tap"))
    with pytest.raises(StepFailed, match="ambiguous"):
        actions._tap_label("Add")
    # presence still passes
    assert ev({"element": "Add"})[0] is True


def test_text_match_preferred_over_desc(screen):
    r = resolver.resolve("Go", xml_str=xml(_node(desc="Go", bounds="[0,0][10,10]"),
                                           _node("Go", bounds="[0,20][10,30]")),
                         strict=True)
    assert r.found and r.y == 25 and not r.ambiguous


# -- unreadable tree --------------------------------------------------------

@pytest.mark.parametrize("cond", [
    {"element": "Office"}, {"not_element": "Office"}, {"screen_has": "Office"}])
def test_unreadable_raises_for_every_condition(dead, cond):
    with pytest.raises(ScreenUnreadable, match="screen could not be read"):
        ev(cond)


def test_unreadable_is_a_step_failure(dead):
    with pytest.raises(StepFailed, match="screen could not be read"):
        actions._assert({"not_element": "Office"}, None)


def test_wait_until_gone_fails_on_dead_device(dead):
    with pytest.raises(StepFailed, match="screen could not be read"):
        actions._wait_until({"not_element": "Office"}, timeout_s=5)


def test_unparseable_xml_is_unreadable(screen):
    screen("not xml")
    with pytest.raises(ScreenUnreadable):
        ev({"not_element": "x"})


def test_label_actions_fail_on_unreadable(dead):
    for fn in (lambda: actions._tap_label("A"), lambda: actions._capture("v", "A"),
               lambda: actions._set_text("A", "1"), lambda: actions._scroll_to("A")):
        with pytest.raises(StepFailed, match="screen could not be read"):
            fn()


def test_engine_if_surfaces_unreadable(dead):
    with pytest.raises(ScreenUnreadable):
        ev({"element": "Office"})  # `if` calls evaluate_condition directly


# -- set_text editable only -------------------------------------------------

EDIT = "android.widget.EditText"


def test_set_text_ignores_heading_with_same_text(screen):
    screen(xml(_node("Name", bounds="[0,0][200,50]")))
    r = resolver.resolve_text_field("Name", strict=True)
    assert r.found is False


def test_set_text_finds_editable_by_hint(screen):
    r = resolver.resolve_text_field("Name", xml_str=xml(
        _node("Name", bounds="[0,0][200,50]"),
        _node("Name", cls=EDIT, bounds="[0,100][200,150]")), strict=True)
    assert r.found and r.y == 125


def test_set_text_label_above_editable(screen):
    r = resolver.resolve_text_field("Initial Cash", xml_str=xml(
        _node("Initial Cash", bounds="[0,0][200,50]"),
        _node("", cls=EDIT, bounds="[0,60][200,110]")), strict=True)
    assert r.found and r.y == 85


def test_set_text_label_must_be_exact(screen):
    r = resolver.resolve_text_field("Cash", xml_str=xml(
        _node("Initial Cash", bounds="[0,0][200,50]"),
        _node("", cls=EDIT, bounds="[0,60][200,110]")), strict=True)
    assert r.found is False


def test_set_text_action_rejects_non_editable(screen, monkeypatch):
    screen(xml(_node("Name", bounds="[0,0][200,50]")))
    monkeypatch.setattr(actions, "_device", lambda: pytest.fail("must not type"))
    with pytest.raises(StepFailed, match="editable field"):
        actions._set_text("Name", "x")


# -- scaffold & examples ----------------------------------------------------

def test_template_documents_matching():
    from android_automation.flows.library import FLOW_TEMPLATE
    assert "contains:" in FLOW_TEMPLATE and "exact" in FLOW_TEMPLATE.lower()


def test_example_flows_validate():
    from pathlib import Path
    from android_automation.flows import validate_flow_file
    for f in sorted((Path(__file__).parent.parent / "flows").glob("*.yaml")):
        assert validate_flow_file(str(f))["ok"], f


# -- stacked rows / beside (bounded field lookup) ---------------------------

def test_stacked_rows_missing_field_does_not_type_into_wrong_row():
    # Label A + field A, then label B with NO field of its own.
    x = xml(_node("Name", bounds="[0,0][200,40]"),
            _node("", cls=EDIT, bounds="[0,40][200,90]"),
            _node("Address", bounds="[0,300][200,340]"))
    ra = resolver.resolve_text_field("Name", xml_str=x, strict=True)
    assert ra.found and ra.y == 65
    rb = resolver.resolve_text_field("Address", xml_str=x, strict=True)
    assert rb.found is False and "no editable field for label 'Address'" in rb.reason


def test_field_far_below_label_is_not_adopted():
    x = xml(_node("Address", bounds="[0,0][200,40]"),
            _node("", cls=EDIT, bounds="[0,500][200,550]"))
    assert resolver.resolve_text_field("Address", xml_str=x, strict=True).found is False


def test_text_between_label_and_field_blocks():
    x = xml(_node("Address", bounds="[0,0][200,40]"),
            _node("Hint text", bounds="[0,45][200,75]"),
            _node("", cls=EDIT, bounds="[0,80][200,130]"))
    assert resolver.resolve_text_field("Address", xml_str=x, strict=True).found is False


def test_label_beside_field():
    x = xml(_node("Qty", bounds="[0,0][80,50]"),
            _node("", cls=EDIT, bounds="[90,0][300,50]"))
    r = resolver.resolve_text_field("Qty", xml_str=x, strict=True)
    assert r.found and r.x == 195


def test_unreadable_error_carries_cause(dead):
    with pytest.raises(ScreenUnreadable, match="device offline"):
        actions._set_text("A", "1")
    with pytest.raises(ScreenUnreadable, match="device offline"):
        ev({"not_element": "x"})


# -- recovery / fallback paths in flows are strict --------------------------

@pytest.fixture
def tapped(monkeypatch):
    from android_automation import recovery, device as dev, analysis
    taps = []
    class D:
        def shell(self, cmd, timeout=None): taps.append(cmd)
    monkeypatch.setattr(dev, "get_device", lambda: D())
    monkeypatch.setattr(analysis, "perform_scroll", lambda **kw: {})
    monkeypatch.setattr(actions, "_device", lambda: D())
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    return taps


def test_strict_tap_failure_then_fallbacks_never_tap_substring(screen, tapped):
    from android_automation import recovery
    screen(xml(_node("Tasks", clickable="true")))
    with pytest.raises(StepFailed):
        actions._tap_label("Task")
    fbs = recovery.derive_fallbacks("tap", {"label": "Task"}) + [
        {"type": "tap_any", "labels": ["Task"]},
        {"type": "scroll_to", "label": "Task", "tap": True, "max_scrolls": 2}]
    tried = recovery.execute_fallbacks(fbs, recovery.RecoveryContext(strict=True))
    assert all("-> ok" not in t for t in tried)
    assert tapped == []


def test_contains_label_works_through_fallbacks(screen, tapped):
    from android_automation import recovery
    screen(xml(_node("Tasks", clickable="true", bounds="[0,0][100,50]")))
    ctx = recovery.RecoveryContext(strict=True)
    assert "-> ok" in recovery.execute_fallbacks(
        [{"type": "scroll_to", "label": "contains:Task"}], ctx)[0]
    assert "-> ok" in recovery.execute_fallbacks(
        [{"type": "tap_any", "labels": ["contains:Task"]}], ctx)[0]
    assert tapped == ["input tap 50 25"]


def test_lenient_fallback_unchanged_for_non_flow_callers(screen, tapped):
    from android_automation import recovery
    screen(xml(_node("Tasks", clickable="true", bounds="[0,0][100,50]")))
    tried = recovery.execute_fallbacks([{"type": "tap_any", "labels": ["task"]}],
                                       recovery.RecoveryContext())
    assert "-> ok" in tried[0]


def test_fallbacks_fail_on_unreadable_in_flows(dead, tapped):
    from android_automation import recovery
    ctx = recovery.RecoveryContext(strict=True)
    for fb in ({"type": "scroll_to", "label": "A"}, {"type": "tap_any", "labels": ["A"]}):
        assert "screen could not be read" in recovery.execute_fallbacks([fb], ctx)[0]


def test_apply_recovery_action_strict(screen, tapped):
    from android_automation import recovery
    screen(xml(_node("Tasks", clickable="true")))
    ra = recovery.RecoveryAction(action="tap", params={"label": "Task"})
    assert recovery.apply_recovery_action(ra, strict=True)["ok"] is False
    assert recovery.apply_recovery_action(ra)["ok"] is True  # lenient default


def test_apply_recovery_action_unreadable_strict(dead, tapped):
    from android_automation import recovery
    for a in ("tap", "scroll_to", "set_text"):
        r = recovery.apply_recovery_action(
            recovery.RecoveryAction(action=a, params={"label": "A"}), strict=True)
        assert r["ok"] is False and "screen could not be read" in r["error"]


# -- containment: Compose label/placeholder inside the field (#43) ----------

def _n(text="", cls="android.view.View", bounds="[0,0][100,50]", kids=(), desc=""):
    return (f"<node text='{text}' content-desc='{desc}' class='{cls}' "
            f"resource-id='' clickable='false' bounds='{bounds}'>"
            + "".join(kids) + "</node>")


def test_label_textview_child_of_edittext():
    x = xml(_n("", cls=EDIT, bounds="[40,200][1040,330]",
               kids=[_n("Amount", cls="android.widget.TextView",
                        bounds="[60,220][300,260]")]))
    r = resolver.resolve_text_field("Amount", xml_str=x, strict=True)
    assert r.found and (r.x, r.y) == (540, 265)


def test_placeholder_sibling_inside_edittext_bounds():
    x = xml(_n("", cls="android.view.View", bounds="[0,100][1080,400]", kids=[
        _n("", cls=EDIT, bounds="[40,200][1040,330]"),
        _n("Search options...", cls="android.widget.TextView",
           bounds="[80,240][600,290]")]))
    r = resolver.resolve_text_field("Search options...", xml_str=x, strict=True)
    assert r.found and (r.x, r.y) == (540, 265)


def test_two_stacked_outlined_fields_pick_the_right_one():
    def field(label, top):
        return _n("", cls=EDIT, bounds=f"[40,{top}][1040,{top + 130}]",
                  kids=[_n(label, cls="android.widget.TextView",
                           bounds=f"[60,{top + 20}][300,{top + 60}]")])
    x = xml(field("Amount", 200), field("Note", 360))
    ra = resolver.resolve_text_field("Amount", xml_str=x, strict=True)
    rn = resolver.resolve_text_field("Note", xml_str=x, strict=True)
    assert ra.found and ra.y == 265
    assert rn.found and rn.y == 425


def test_two_fields_containing_same_label_is_ambiguous():
    def field(top):
        return _n("", cls=EDIT, bounds=f"[40,{top}][1040,{top + 130}]",
                  kids=[_n("Amount", cls="android.widget.TextView",
                           bounds=f"[60,{top + 20}][300,{top + 60}]")])
    r = resolver.resolve_text_field("Amount", xml_str=xml(field(200), field(360)),
                                    strict=True)
    assert r.found is False and r.ambiguous


def test_contains_and_regex_prefix_with_containment():
    x = xml(_n("", cls=EDIT, bounds="[40,200][1040,330]",
               kids=[_n("Search options...", cls="android.widget.TextView",
                        bounds="[60,220][600,260]")]))
    assert resolver.resolve_text_field("contains:Search", xml_str=x, strict=True).found
    assert resolver.resolve_text_field("regex:^Search", xml_str=x, strict=True).found
    assert not resolver.resolve_text_field("Search", xml_str=x, strict=True).found


def test_non_editable_container_with_single_editable_descendant():
    x = xml(_n("", bounds="[40,200][1040,400]", kids=[
        _n("Amount", cls="android.widget.TextView", bounds="[60,205][300,240]"),
        _n("", cls=EDIT, bounds="[60,250][1020,390]")]))
    r = resolver.resolve_text_field("Amount", xml_str=x, strict=True)
    assert r.found and r.y == 320


def test_non_editable_container_with_two_editables_is_not_adopted():
    x = xml(_n("", bounds="[0,0][1080,1900]", kids=[
        _n("Amount", cls="android.widget.TextView", bounds="[60,5][300,40]"),
        _n("", cls=EDIT, bounds="[60,900][1020,1000]"),
        _n("", cls=EDIT, bounds="[60,1100][1020,1200]")]))
    assert not resolver.resolve_text_field("Amount", xml_str=x, strict=True).found


def test_heading_in_big_container_does_not_adopt_distant_field():
    x = xml(_n("", bounds="[0,0][1080,1900]", kids=[
        _n("Settings", cls="android.widget.TextView", bounds="[60,5][300,40]"),
        _n("Other text", cls="android.widget.TextView", bounds="[60,500][300,540]"),
        _n("", cls=EDIT, bounds="[60,900][1020,1000]")]))
    assert not resolver.resolve_text_field("Settings", xml_str=x, strict=True).found


def test_containment_label_outside_field_still_not_a_match():
    x = xml(_n("Amount", cls="android.widget.TextView", bounds="[0,0][200,40]"),
            _n("", cls=EDIT, bounds="[0,800][400,900]"))
    assert not resolver.resolve_text_field("Amount", xml_str=x, strict=True).found


# -- straddling Material3 floating label (overlap >= 50% of label) ----------

def _tv(text, bounds, desc=""):
    return _n(text, cls="android.widget.TextView", bounds=bounds, desc=desc)


def test_straddling_label_with_helper_text():
    x = xml(_n("", bounds="[40,150][1040,400]", kids=[
        _n("", cls=EDIT, bounds="[40,200][1040,330]"),
        _tv("Amount", "[60,185][300,215]"),
        _tv("Required", "[60,335][300,365]"),
        _tv("0/20", "[900,335][1030,365]")]))
    r = resolver.resolve_text_field("Amount", xml_str=x, strict=True)
    assert r.found and r.y == 265


def test_straddling_label_with_icon_content_desc():
    x = xml(_n("", bounds="[40,150][1040,400]", kids=[
        _n("", cls=EDIT, bounds="[40,200][1040,330]"),
        _tv("Amount", "[60,185][300,215]"),
        _n("", cls="android.widget.ImageView", bounds="[960,240][1020,300]",
           desc="Clear")]))
    r = resolver.resolve_text_field("Amount", xml_str=x, strict=True)
    assert r.found and r.y == 265


def test_straddling_label_in_screen_wide_container_with_one_field():
    x = xml(_n("", bounds="[0,0][1080,1900]", kids=[
        _tv("Title", "[60,20][400,60]"),
        _tv("Amount", "[60,785][300,815]"),
        _n("", cls=EDIT, bounds="[40,800][1040,930]")]))
    r = resolver.resolve_text_field("Amount", xml_str=x, strict=True)
    assert r.found and r.y == 865


def test_straddling_label_between_stacked_fields_picks_lower():
    # label y 340-370: 10px over the upper field (200-350), 20px over the lower.
    x = xml(_n("", cls=EDIT, bounds="[40,200][1040,350]"),
            _n("", cls=EDIT, bounds="[40,350][1040,500]"),
            _tv("Note", "[60,340][300,370]"))
    r = resolver.resolve_text_field("Note", xml_str=x, strict=True)
    assert r.found and r.y == 425


def test_straddling_label_equal_overlap_is_ambiguous():
    x = xml(_n("", cls=EDIT, bounds="[40,200][1040,350]"),
            _n("", cls=EDIT, bounds="[40,350][1040,500]"),
            _tv("Note", "[60,335][300,365]"))
    r = resolver.resolve_text_field("Note", xml_str=x, strict=True)
    assert r.found is False and r.ambiguous


def test_label_overlapping_less_than_half_is_not_contained():
    # 30 of 80px inside the field (37.5%); too little overlap, not below/beside either.
    x = xml(_n("", cls=EDIT, bounds="[40,200][1040,330]"),
            _tv("Amount", "[60,150][300,230]"))
    assert not resolver.resolve_text_field("Amount", xml_str=x, strict=True).found


# -- clickability tiebreak (#64) -------------------------------------------

_INBOX_TIE = ("label 'Inbox' matched 2 elements; chose the only clickable one "
              "(bounds [0,500][100,560])")


def _inbox_title_and_tab(screen):
    screen(xml(_node("Inbox", bounds="[0,0][100,20]"),
               _node("Inbox", clickable="true", bounds="[0,500][100,560]")))


def test_two_clickable_matches_still_fail(screen):
    screen(xml(_node("Inbox", clickable="true", bounds="[0,0][10,10]"),
               _node("Inbox", clickable="true", bounds="[0,20][10,30]")))
    r = resolver.resolve("Inbox", strict=True)
    assert r.ambiguous
    assert r.tiebreak == ""


def test_one_clickable_plus_non_clickable_passes_with_note(screen):
    _inbox_title_and_tab(screen)
    r = resolver.resolve("Inbox", strict=True)
    assert r.found and not r.ambiguous
    assert (r.x, r.y) == (50, 530)
    assert r.tiebreak == _INBOX_TIE


def test_flow_tiebreak_adds_step_note_and_warning(screen, monkeypatch, tmp_path):
    _inbox_title_and_tab(screen)
    taps = []

    class D:
        def shell(self, cmd, timeout=None):
            taps.append(cmd)

    monkeypatch.setattr(actions, "_device", lambda: D())
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Inbox"}, "self_heal": False}])
    r = engine.run_flow(flow, artifacts_dir=tmp_path)
    assert r.ok and taps == ["input tap 50 530"]
    assert r.steps[0].note == _INBOX_TIE
    assert r.warnings == [f"#0 tap 'Inbox': {_INBOX_TIE}"]
    d = r.to_dict()
    assert d["warnings"] == r.warnings
    assert d["steps"][0]["note"] == _INBOX_TIE


def test_unique_match_has_no_note_and_no_warnings_key(screen, monkeypatch, tmp_path):
    screen(xml(_node("Inbox", clickable="true", bounds="[0,500][100,560]")))

    class D:
        def shell(self, cmd, timeout=None):
            pass

    monkeypatch.setattr(actions, "_device", lambda: D())
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    flow = FlowDef(name="t", steps=[{"tap": {"label": "Inbox"}, "self_heal": False}])
    r = engine.run_flow(flow, artifacts_dir=tmp_path)
    assert r.ok and r.warnings == []
    assert r.steps[0].note == ""
    d = r.to_dict()
    assert "warnings" not in d
    assert "note" not in d["steps"][0]
