"""Smaller tool results (#35): new-screen diffs and paused flow reports."""

from __future__ import annotations

import json

import payload_screens as screens
import pytest

from android_automation import device as dev
from android_automation import recovery, tools, ui_diff
from android_automation import view_tree as vt
from android_automation import window as win
from android_automation.flows import engine
from android_automation.flows.actions import StepFailed

ACTIVITY = "com.example.app/.MainActivity"
DIALOG = {"activity": "com.example.app/.PickerDialog", "package": "com.example.app",
          "isDialog": True, "visible": True}


@pytest.fixture(autouse=True)
def _no_device(monkeypatch):
    monkeypatch.setattr(win, "get_viewport", lambda *a, **k: {"w": 1080, "h": 2400})
    monkeypatch.setattr(win, "get_window_info", lambda: {"windows": [], "hasDialog": False})


def _snap(xml, dialog=False, activity=ACTIVITY):
    wi = {"windows": [DIALOG] if dialog else [], "hasDialog": dialog}
    return ui_diff.build_snapshot(xml, wi, activity)


def _picker_xml(n=12):
    """A list dialog with more options than the summary names."""
    rows = "".join(screens.node("widget.Button", f"[90,{600 + i * 100}][990,{690 + i * 100}]",
                                text=f"Table {i + 1}", clickable=True) for i in range(n))
    title = screens.node("widget.TextView", "[90,480][990,580]", text="Choose a table")
    return f"<hierarchy rotation=\"0\">{title}{rows}</hierarchy>"


def _with_lists(monkeypatch, before, after):
    """The rendering with the node lists (what a new screen used to return)."""
    with monkeypatch.context() as m:
        m.setattr(ui_diff, "screen_change", lambda b, a: "update")
        return ui_diff.render(before, after)


def test_new_screen_returns_full_summary_without_lists(monkeypatch):
    before, after = _snap(screens.catalog_screen()), _snap(screens.checkout_screen())
    out = ui_diff.render(before, after)
    assert "- **screen**: new screen" in out
    for gone in ("+ added", "- removed", "~ modified"):
        assert gone not in out
    # the old 6-line cut ended before these
    assert '**Screen:** "Checkout"' in out
    assert "**Actions (14):**" in out and "**Toggles:**" in out
    assert "elements: 78 → 32 (-46)" in out
    old = _with_lists(monkeypatch, before, after)
    assert len(out.encode()) < 900 < 2000 < len(old.encode())
    # programmatic callers still get the data
    data = ui_diff.diff(before, after)
    assert data["added"] and data["removed"] and data["modified"]


def test_new_activity_keeps_activity_line():
    out = ui_diff.render(_snap(screens.catalog_screen()),
                         _snap(screens.checkout_screen(), activity="com.example.app/.Pay"))
    assert f"- **activity**: {ACTIVITY} → com.example.app/.Pay" in out
    assert "+ added" not in out


def test_update_keeps_lists():
    xml = screens.checkout_screen()
    out = ui_diff.render(_snap(xml), _snap(xml.replace("$23.76", "$25.00")))
    assert "- **screen**: update" in out
    assert "**~ modified (2)**" in out


def test_dialog_contents_are_all_listed():
    out = ui_diff.render(_snap(screens.catalog_screen()), _snap(_picker_xml(), dialog=True))
    assert "- **dialog opened**" in out
    assert "Dialogs (1):** .PickerDialog" in out
    assert "**dialog contents (13)**" in out
    assert "Choose a table" in out
    for i in range(12):
        assert f'"Table {i + 1}" @' in out  # the summary alone names only 8
    assert "- removed" not in out


def test_dialog_to_dialog_lists_contents():
    other = _picker_xml().replace("Table ", "Seat ")
    out = ui_diff.render(_snap(_picker_xml(), dialog=True), _snap(other, dialog=True))
    assert '"Seat 12" @' in out


def test_long_dialog_says_how_many_were_left_out():
    out = ui_diff.render(_snap(screens.catalog_screen()), _snap(_picker_xml(40), dialog=True))
    assert "… and 11 more" in out


def test_dialog_over_a_kept_screen_keeps_the_added_list():
    base = screens.checkout_screen()
    ok = screens.node("widget.Button", "[300,1100][780,1200]", text="Confirm", clickable=True)
    out = ui_diff.render(_snap(base),
                         _snap(base.replace("</hierarchy>", ok + "</hierarchy>"), dialog=True))
    assert "- **dialog opened**" in out
    assert '+ Button "Confirm"' in out


def test_unreadable_summary_falls_back_to_lists():
    before, after = _snap(screens.catalog_screen()), _snap(screens.checkout_screen())
    after = dict(after, xml="not xml")
    assert "**+ added" in ui_diff.render(before, after)


# ── paused flow reports ──────────────────────────────────────────────────

FLOW = """\
name: checkout
steps:
  - {tap: {label: Home}}
  - {tap: {label: Drinks}}
  - {tap: {label: Add Espresso}}
  - {tap: {label: Pay now}, goal: Charge the bill, hint: Bottom of the screen}
  - {tap: {label: Done}}
"""


@pytest.fixture
def flow_file(monkeypatch, tmp_path):
    def tap(label, **kw):
        if label == "Pay now":
            raise StepFailed(f"element '{label}' not found")
        return {"label": label, "x": 1, "y": 2}

    def scroll_to(**kw):
        raise StepFailed("'Pay now' not found after 8 scrolls")

    monkeypatch.setattr(engine, "_tap_label", tap)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    monkeypatch.setitem(recovery.FALLBACK_EXECUTORS, "scroll_to", scroll_to)
    monkeypatch.setattr(vt, "get_view_xml", screens.catalog_screen)
    monkeypatch.setattr(dev, "quick_activity", lambda: ACTIVITY)
    path = tmp_path / "checkout.yaml"
    path.write_text(FLOW)
    with recovery._runs_lock:
        recovery._runs.clear()
    yield path
    with recovery._runs_lock:
        recovery._runs.clear()


def _call(handler, path, **kw):
    return handler({"path_or_name": str(path), **kw})[0].text


@pytest.mark.parametrize("handler,extra", [
    (tools.handle_run_flow_with_recovery, {}),
    (tools.handle_run_flow, {"recovery": True}),
])
def test_paused_report_is_smaller_and_still_resumable(monkeypatch, flow_file, handler, extra):
    out = _call(handler, flow_file, **extra)
    with monkeypatch.context() as m:
        m.setattr(tools, "_compact_flow_report", lambda report: report)
        old = _call(handler, flow_file, **extra)
    assert len(out.encode()) < len(old.encode()) - 400

    report = json.loads(out)
    rc = report["recovery_context"]
    for key in ("run_id", "failed_step_index", "failed_path", "resume_scope", "failed_action",
                "failed_label", "error", "step_goal", "step_hint", "remaining_steps",
                "prior_attempts", "ui_tree", "screen_description", "current_activity", "vars"):
        assert key in rc
    assert "not found after 8 scrolls" in rc["prior_attempts"][0]["result"]
    assert "fallbacks_tried" not in rc and "element" not in rc
    assert out.count("not found after 8 scrolls") == 1
    assert report["failure"]["path"] == "tap 'Pay now'"
    assert set(report["steps"][0]) == {"index", "step_type", "status", "detail", "elapsed_s"}

    resumed = json.loads(_call(handler, flow_file, recovery_context=rc,
                               recovery_action={"action": "wait", "params": {"seconds": 0}},
                               test_patch=[{"op": "skip_step", "step_index": 3}]))
    assert resumed["status"] == "passed_after_recovery"


def test_compaction_keeps_non_duplicate_data():
    child = {"index": 0, "name": "", "captures": {}, "children": [], "fallbacks_tried": ["a"]}
    report = {"status": "needs_recovery",
              "steps": [{"index": 0, "name": "n", "captures": {"v": "1"}, "children": [child]}],
              "recovery_context": {"failed_label": "Pay", "fallbacks_tried": ["a", "b"],
                                   "prior_attempts": [], "element": {"ref": "r", "label": "Pay"}}}
    out = tools._compact_flow_report(report)
    assert out["steps"][0]["captures"] == {"v": "1"}
    assert out["steps"][0]["children"] == [{"index": 0, "fallbacks_tried": ["a"]}]
    assert out["recovery_context"]["fallbacks_tried"] == ["a", "b"]
    assert out["recovery_context"]["element"] == {"ref": "r", "label": "Pay"}
