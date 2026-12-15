"""Suite recovery (#78): mid-piece resume, patches inside a piece (step_path),
continue_on_failure, per-piece results, and the unchanged non-suite shape.

The device is faked at the boundary: taps and captures are stubs, the screen
is a fake UI tree. The real engine, parser, library and recovery run code.
"""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from android_automation import recovery, resolver, tools
from android_automation.flows import engine
from android_automation.flows.actions import StepFailed
from android_automation.flows.models import FlowDef
from android_automation.flows.parser import parse_flow


def _xml(*labels):
    nodes = "".join(
        f"<node text='{t}' content-desc='' class='android.widget.TextView' "
        f"clickable='false' bounds='[0,0][100,50]' resource-id=''/>" for t in labels)
    return f"<?xml version='1.0'?><hierarchy>{nodes}</hierarchy>"


@pytest.fixture(autouse=True)
def device(monkeypatch, tmp_path):
    state = SimpleNamespace(taps=[], captures=[], broken=set(), screen=["Home"],
                            capture_values={"Count": "7"})

    def fake_tap(label):
        state.taps.append(label)
        if label in state.broken:
            raise StepFailed(f"element '{label}' not found")
        return {"label": label, "x": 1, "y": 2}

    def fake_capture(var, label, attr="text"):
        state.captures.append(var)
        value = state.capture_values[label]
        return {"var": var, "value": value, "label": label, "tiebreak": ""}

    monkeypatch.setattr(engine, "_tap_label", fake_tap)
    monkeypatch.setattr(engine, "_capture", fake_capture)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    monkeypatch.setattr(resolver, "get_view_xml", lambda: _xml(*state.screen))
    monkeypatch.setattr(recovery, "build_recovery_context",
                        lambda error, failed_action="", failed_label="", fallbacks_tried=None:
                        recovery.RecoveryContext(failed_action=failed_action,
                                                 failed_label=failed_label, error=error))
    monkeypatch.setattr(recovery, "apply_recovery_action",
                        lambda a, strict=False: {"ok": True})
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return state


@pytest.fixture(autouse=True)
def _fresh_run_store():
    """Recovery run records are module-level state: start and end each test empty."""
    with recovery._runs_lock:
        recovery._runs.clear()
    yield
    with recovery._runs_lock:
        recovery._runs.clear()


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def _tap(label):
    return f"  - {{tap: {{label: \"{label}\"}}, self_heal: false}}"


def _piece(*lines):
    return "\n".join(["steps:", *lines]) + "\n"


@pytest.fixture
def suite_dir(tmp_path):
    """Three pieces (A, B, C) and a suite that uses them in order."""
    _write(tmp_path / "piece_a.yaml", "name: piece_a\noutputs: [m]\n" + _piece(
        "  - capture: {var: m, from: {label: Count}}"))
    _write(tmp_path / "piece_b.yaml", "name: piece_b\n" + _piece(
        _tap("B1"), _tap("B2"), _tap("B3")))
    _write(tmp_path / "piece_c.yaml", "name: piece_c\n" + _piece(_tap("C1")))
    _write(tmp_path / "suite.yaml", "name: suite\nsteps:\n"
           "  - use: {flow: piece_a.yaml}\n    name: a\n"
           "  - use: {flow: piece_b.yaml}\n    name: b\n"
           "  - use: {flow: piece_c.yaml}\n    name: c\n")
    return tmp_path


def _call(path, **kw):
    out = tools.handle_run_flow_with_recovery({"path_or_name": str(path), **kw})
    return json.loads(out[0].text)


def _statuses(d):
    return [p["status"] for p in d["pieces"]]


# -- the non-suite shape is unchanged -----------------------------------------


def test_non_suite_result_has_no_pieces_key(tmp_path):
    flow = FlowDef(name="plain", steps=[{"tap": {"label": "A"}, "self_heal": False}])
    d = engine.run_flow(flow).to_dict()
    assert d["status"] == "passed"
    assert "pieces" not in d
    assert "continue_on_failure" not in json.dumps(d)


def test_suite_result_lists_every_piece(suite_dir):
    d = _call(suite_dir / "suite.yaml")
    assert d["ok"] is True and d["status"] == "passed"
    assert _statuses(d) == ["passed", "passed", "passed"]
    assert [p["name"] for p in d["pieces"]] == ["piece_a.yaml", "piece_b.yaml", "piece_c.yaml"]
    assert all(isinstance(p["elapsed_s"], float) for p in d["pieces"])


def test_plain_suite_run_stops_at_the_failed_piece_and_lists_the_rest(suite_dir, device):
    device.broken.add("B2")
    d = engine.run_flow(parse_flow_file_for(suite_dir / "suite.yaml")).to_dict()
    assert d["ok"] is False and d["status"] == "failed"
    assert _statuses(d) == ["passed", "failed", "not_run"]
    assert d["pieces"][1]["failure"]["step_path"] == [1, 1]
    assert d["failure"]["path"] == "use:piece_b.yaml > tap 'B2'"
    assert device.taps == ["B1", "B2"]  # piece C never ran


def parse_flow_file_for(path):
    from android_automation.flows.parser import parse_flow_file
    return parse_flow_file(path)


# -- mid-piece resume ---------------------------------------------------------


def test_resume_mid_piece_skips_only_the_failed_step(suite_dir, device):
    device.broken.add("B2")
    first = _call(suite_dir / "suite.yaml", recovery=True)
    assert first["status"] == "needs_recovery" and first["ok"] is False
    rc = first["recovery_context"]
    assert rc["failed_step_index"] == 1 and rc["failed_step_path"] == [1, 1]
    assert rc["resume_scope"] == "piece_step"
    assert first["resume_from"] == 1
    assert first["failure"]["step_path"] == [1, 1]
    assert _statuses(first) == ["passed", "needs_recovery", "not_run"]
    assert device.taps == ["B1", "B2"]

    second = _call(suite_dir / "suite.yaml", recovery_context=rc,
                   recovery_action={"action": "skip"})
    assert second["status"] == "passed_after_recovery" and second["ok"] is True
    assert device.taps == ["B1", "B2", "B3", "C1"]  # B1 was not run again
    assert _statuses(second) == ["passed", "passed_after_recovery", "passed"]
    assert second["skipped_steps"] == ["use:piece_b.yaml > tap 'B2'"]
    assert len(second["steps"]) == 3  # every piece, including the one before the pause


def test_resume_mid_piece_retries_from_the_failed_step_after_a_fix(suite_dir, device):
    device.broken.add("B2")
    rc = _call(suite_dir / "suite.yaml", recovery=True)["recovery_context"]
    device.broken.clear()
    second = _call(suite_dir / "suite.yaml", recovery_context=rc)
    assert second["ok"] is True
    assert device.taps == ["B1", "B2", "B2", "B3", "C1"]
    assert _statuses(second) == ["passed", "passed", "passed"]


def test_resume_restores_vars_from_the_run_record(suite_dir, device):
    # Piece A captures m (an output); piece B captures n, then fails on "item ${n}".
    _write(suite_dir / "piece_b.yaml", "name: piece_b\noutputs: [n]\n" + _piece(
        "  - capture: {var: n, from: {label: Count}}",
        '  - {tap: {label: "item ${n}"}, self_heal: false}',
        _tap("B3")))
    # Vars do not leak into a piece: piece C gets m and n through with:.
    _write(suite_dir / "piece_c.yaml", "name: piece_c\ninputs:\n  m: string\n  n: string\n"
           + _piece('  - {tap: {label: "C ${m}${n}"}, self_heal: false}'))
    _write(suite_dir / "suite.yaml", "name: suite\nsteps:\n"
           "  - use: {flow: piece_a.yaml}\n"
           "  - use: {flow: piece_b.yaml}\n"
           "  - use:\n      flow: piece_c.yaml\n      with: {m: \"${m}\", n: \"${n}\"}\n")
    device.broken.add("item 7")
    rc = _call(suite_dir / "suite.yaml", recovery=True)["recovery_context"]
    device.broken.clear()
    second = _call(suite_dir / "suite.yaml", recovery_context=rc)
    assert second["ok"] is True
    assert device.captures == ["m", "n"]  # captured once each: nothing re-ran
    assert device.taps == ["item 7", "item 7", "B3", "C 77"]
    assert second["final_vars"]["m"] == "7" and second["final_vars"]["n"] == "7"


# -- test_patch inside a piece ------------------------------------------------


def test_patch_inside_a_piece_applies_for_this_run_only(suite_dir, device):
    device.broken.add("B2")
    rc = _call(suite_dir / "suite.yaml", recovery=True)["recovery_context"]
    device.broken.discard("B2")
    before = hashlib.sha256((suite_dir / "piece_b.yaml").read_bytes()).hexdigest()
    patch = [{"op": "update_step", "step_path": [1, 1],
              "fields": {"tap": {"label": "B2 fixed"}}}]
    second = _call(suite_dir / "suite.yaml", recovery_context=rc, test_patch=patch)
    assert second["ok"] is True and second["status"] == "passed_after_recovery"
    assert device.taps == ["B1", "B2", "B2 fixed", "B3", "C1"]
    assert second["patched_steps"] == [
        {"op": "update_step", "step_path": [1, 1], "applied": "piece 1: update_step[1]"}]
    assert hashlib.sha256((suite_dir / "piece_b.yaml").read_bytes()).hexdigest() == before


def test_patch_persists_across_a_second_pause_in_the_same_run(suite_dir, device):
    device.broken.update({"B2", "B3"})
    rc = _call(suite_dir / "suite.yaml", recovery=True)["recovery_context"]
    fix_b2 = [{"op": "update_step", "step_path": [1, 1],
               "fields": {"tap": {"label": "B2 fixed"}}}]
    second = _call(suite_dir / "suite.yaml", recovery_context=rc, test_patch=fix_b2)
    assert second["status"] == "needs_recovery"
    assert second["failure"]["step_path"] == [1, 2]
    device.broken.clear()
    third = _call(suite_dir / "suite.yaml", recovery_context=second["recovery_context"])
    assert third["ok"] is True
    assert device.taps == ["B1", "B2", "B2 fixed", "B3", "B3", "C1"]
    assert _statuses(third) == ["passed", "passed", "passed"]


@pytest.mark.parametrize("patch, text", [
    ([{"op": "skip_step", "step_path": [1]}], "step_path must be [piece_index, step_index]"),
    ([{"op": "skip_step", "step_path": [9, 0]}], "piece index 9 out of range"),
    ([{"op": "skip_step", "step_path": [1, 0], "step_index": 0}], "not both"),
    ([{"op": "skip_step", "step_path": [0, 0]}], "already ran"),
    ([{"op": "skip_step", "step_path": [1, 99]}], "out of range"),
])
def test_bad_step_path_fails_the_call_and_keeps_the_run(suite_dir, device, patch, text):
    device.broken.add("B2")
    rc = _call(suite_dir / "suite.yaml", recovery=True)["recovery_context"]
    bad = _call(suite_dir / "suite.yaml", recovery_context=rc, test_patch=patch)
    assert bad["status"] == "failed" and bad["failure"]["kind"] == "test_patch"
    assert text in bad["error"]
    assert bad["failure"]["resumable"] is True
    device.broken.discard("B2")
    ok = _call(suite_dir / "suite.yaml", recovery_context=rc)
    assert ok["ok"] is True


def test_step_path_on_a_non_suite_is_a_test_patch_failure(tmp_path, device):
    flow_file = _write(tmp_path / "plain.yaml", "name: plain\nsteps:\n"
                       "  - {tap: {label: A}, self_heal: false}\n")
    d = _call(flow_file, test_patch=[{"op": "skip_step", "step_path": [0, 0]}])
    assert d["failure"]["kind"] == "test_patch"
    assert "needs a suite" in d["error"]


# -- continue_on_failure ------------------------------------------------------


def _screen_suite(tmp_path):
    _write(tmp_path / "bad.yaml", "name: bad\n" + _piece(_tap("Nope")))
    _write(tmp_path / "settings.yaml",
           "name: settings\nstarts_on: {element: Settings}\n" + _piece(_tap("S1")))
    _write(tmp_path / "after.yaml", "name: after\n" + _piece(_tap("C1")))
    return _write(tmp_path / "suite.yaml", "name: suite\ncontinue_on_failure: true\nsteps:\n"
                  "  - use: {flow: bad.yaml}\n"
                  "  - use: {flow: settings.yaml}\n"
                  "  - use: {flow: after.yaml}\n")


def test_continue_on_failure_reports_blocked_and_moves_on(tmp_path, device):
    path = _screen_suite(tmp_path)
    device.broken.add("Nope")
    d = engine.run_flow(parse_flow_file_for(path)).to_dict()
    assert d["ok"] is False and d["status"] == "failed"
    assert _statuses(d) == ["failed", "blocked", "passed"]
    assert d["pieces"][1]["failure"]["kind"] == "starts_on"
    assert d["failure"]["index"] == 0 and d["failure"]["step_path"] == [0, 0]
    assert device.taps == ["Nope", "C1"]  # settings never ran: its screen is not up
    assert len(d["steps"]) == 3


def test_without_continue_the_suite_stops_at_the_failure(tmp_path, device):
    path = _screen_suite(tmp_path)
    text = path.read_text().replace("continue_on_failure: true\n", "")
    path.write_text(text)
    device.broken.add("Nope")
    d = engine.run_flow(parse_flow_file_for(path)).to_dict()
    assert _statuses(d) == ["failed", "not_run", "not_run"]
    assert device.taps == ["Nope"]


def test_continue_on_failure_runs_a_piece_whose_screen_holds(tmp_path, device):
    path = _screen_suite(tmp_path)
    device.broken.add("Nope")
    device.screen = ["Settings"]
    d = engine.run_flow(parse_flow_file_for(path)).to_dict()
    assert _statuses(d) == ["failed", "passed", "passed"]
    assert device.taps == ["Nope", "S1", "C1"]


def test_continue_on_failure_must_be_true_or_false(tmp_path):
    with pytest.raises(ValueError) as exc:
        parse_flow('name: s\ncontinue_on_failure: "yes"\nsteps:\n'
                   '  - use: {flow: x.yaml}\n')
    assert "must be true or false" in str(exc.value)


def test_continue_on_failure_is_a_suite_only_option():
    with pytest.raises(ValueError) as exc:
        parse_flow("name: s\ncontinue_on_failure: true\nsteps:\n  - tap: {label: A}\n")
    assert "applies to suites only" in str(exc.value)
