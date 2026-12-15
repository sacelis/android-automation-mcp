"""Flow recovery path (#38): round trip, immutability, outcome, cap, vars."""

from __future__ import annotations

import hashlib
import json

import pytest

from android_automation import recovery, tools
from android_automation.flows import engine
from android_automation.flows.actions import StepFailed
from android_automation.flows.models import FlowDef

FLOW_YAML = """\
# keep this comment
name: rec
steps:
  - {tap: {label: Home}, self_heal: false}
  - {tap: {label: Nope}, self_heal: false}
  - {tap: {label: Done}, self_heal: false}
"""


@pytest.fixture(autouse=True)
def device(monkeypatch, tmp_path):
    calls = []

    def fake_tap(label):
        calls.append(label)
        if "Nope" in label:
            raise StepFailed(f"element '{label}' not found")
        return {"label": label, "x": 1, "y": 2}

    monkeypatch.setattr(engine, "_tap_label", fake_tap)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    monkeypatch.setattr(recovery, "build_recovery_context",
                        lambda **kw: recovery.RecoveryContext(**kw))
    monkeypatch.setattr(recovery, "apply_recovery_action",
                        lambda a, strict=False: {"ok": a.params.get("ok", True)})
    return calls


@pytest.fixture(autouse=True)
def _fresh_run_store():
    """Recovery run records are module-level state: start and end each test empty."""
    with recovery._runs_lock:
        recovery._runs.clear()
    yield
    with recovery._runs_lock:
        recovery._runs.clear()


@pytest.fixture
def flow_file(tmp_path):
    p = tmp_path / "rec.yaml"
    p.write_text(FLOW_YAML)
    return p


def UNKNOWN_RUN(run_id):
    return recovery.unknown_run_message(run_id)


def _run_id(flow, **kw):
    """First (failing) recovery run of ``flow``; returns its server run id."""
    r = engine.run_flow(flow, recovery=True, **kw)
    assert r.status == "needs_recovery"
    return r.recovery_context["run_id"]


def _call(path, **kw):
    out = tools.handle_run_flow_with_recovery({"path_or_name": str(path), **kw})
    return json.loads(out[0].text)


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_round_trip_through_tool_handler(flow_file):
    first = _call(flow_file)
    assert first["status"] == "needs_recovery" and first["ok"] is False
    json.dumps(first)  # serializable, no circular reference
    g = first["_recovery_guidance"]
    assert "_last_result" not in json.dumps(g)
    second = _call(flow_file, recovery_context=first["recovery_context"],
                   recovery_action={"action": "skip"})
    assert second["status"] == "passed_after_recovery" and second["ok"] is True
    assert second["recovered"] is True
    assert second["skipped_steps"] == ["tap 'Nope'"]
    assert second["recovery_actions"][0]["action"] == "skip"
    assert second["steps"][0]["status"] == "skipped"


def test_flow_file_never_modified(flow_file):
    before = _sha(flow_file)
    first = _call(flow_file)
    second = _call(flow_file, recovery_context=first["recovery_context"],
                   test_patch=[{"op": "skip_step", "step_index": 1},
                               {"op": "update_step", "step_index": 2, "fields": {"name": "last"}}])
    assert second["status"] == "passed_after_recovery"
    assert [p["op"] for p in second["patched_steps"]] == ["skip_step", "update_step"]
    assert _sha(flow_file) == before
    # still a valid flow afterwards
    from android_automation.flows import validate_flow_file
    assert validate_flow_file(str(flow_file))["ok"]


def test_patch_survives_across_iterations(flow_file):
    first = _call(flow_file)
    # fix step 1 by replacing it, but keep failing elsewhere: patch then fail again
    second = _call(flow_file, recovery_context=first["recovery_context"],
                   test_patch=[{"op": "update_step", "step_index": 1,
                                "fields": {"tap": {"label": "Nope2"}}}])
    assert second["status"] == "needs_recovery"
    third = _call(flow_file, recovery_context=second["recovery_context"],
                  test_patch=[{"op": "replace_step", "step_index": 1,
                               "step": {"tap": {"label": "Ok"}, "self_heal": False}}])
    assert third["status"] == "passed_after_recovery"
    assert len(third["patched_steps"]) == 2


def test_skip_is_never_plain_passed():
    flow = FlowDef(name="f", steps=[{"tap": {"label": "Nope"}, "self_heal": False},
                                    {"tap": {"label": "Ok"}, "self_heal": False}])
    r = engine.run_flow(flow, resume_from=0, recovery_action={"action": "skip"},
                        recovery=True, run_id=_run_id(flow))
    d = r.to_dict()
    assert d["status"] == "passed_after_recovery" and d["ok"] and d["recovered"]
    assert d["skipped_steps"] and d["recovery_actions"]


def test_failed_recovery_action_is_reported_and_run_fails():
    flow = FlowDef(name="f", steps=[{"tap": {"label": "Nope"}, "self_heal": False}])
    r = engine.run_flow(flow, resume_from=0, run_id=_run_id(flow),
                        recovery_action={"action": "tap", "params": {"ok": False}},
                        recovery=True)
    d = r.to_dict()
    assert d["status"] == "failed" and d["ok"] is False and d["recovered"] is False
    assert d["recovery_actions"][0]["ok"] is False
    assert d["failure"]["kind"] == "recovery_action"


def test_self_heal_makes_passed_after_recovery(monkeypatch):
    n = {"c": 0}

    def flaky(label):
        n["c"] += 1
        if n["c"] == 1:
            raise StepFailed("off screen")
        return {"label": label, "x": 0, "y": 0}

    monkeypatch.setattr(engine, "_tap_label", flaky)
    monkeypatch.setattr(recovery, "execute_fallbacks", lambda fbs, ctx: ["scroll_to({}) -> ok"])
    r = engine.run_flow(FlowDef(name="f", steps=[{"tap": {"label": "Go"}}]))
    d = r.to_dict()
    assert d["status"] == "passed_after_recovery" and d["ok"]
    assert d["self_healed_steps"][0]["path"] == "tap 'Go'"


def test_cap_enforced_without_client_iteration(flow_file):
    first = _call(flow_file, max_iterations=2)
    ctx = first["recovery_context"]
    r1 = _call(flow_file, recovery_context=ctx, max_iterations=2)
    r2 = _call(flow_file, recovery_context=ctx, max_iterations=2)
    assert r1["status"] == r2["status"] == "needs_recovery"
    r3 = _call(flow_file, recovery_context=ctx, max_iterations=2)
    assert r3["status"] == "failed" and r3["ok"] is False
    assert r3["error"] == "recovery iteration cap reached"
    # and a client cannot exceed the hard cap
    assert recovery.effective_iteration_cap(10_000) == recovery.HARD_MAX_RECOVERY_ITERATIONS


def test_cap_stays_exhausted_when_context_is_resent(flow_file):
    first = _call(flow_file, max_iterations=2)
    ctx = first["recovery_context"]
    outs = [_call(flow_file, recovery_context=ctx, max_iterations=2) for _ in range(4)]
    assert [o["status"] for o in outs[:2]] == ["needs_recovery"] * 2
    for o in outs[2:]:  # r3 and r4: still failed, counter was not reset
        assert o["status"] == "failed" and o["error"] == "recovery iteration cap reached"


def test_altered_or_missing_run_id_is_rejected(flow_file):
    first = _call(flow_file)
    ctx = dict(first["recovery_context"])
    # Mutate the last char to a different one (a no-op when it was already "0").
    bad_id = ctx["run_id"][:-1] + ("0" if ctx["run_id"][-1] != "0" else "1")
    bad = _call(flow_file, recovery_context=dict(ctx, run_id=bad_id))
    assert bad["status"] == "failed" and bad["error"] == UNKNOWN_RUN(bad_id)
    ctx.pop("run_id")
    none = _call(flow_file, recovery_context=ctx)
    assert none["error"] == UNKNOWN_RUN("")
    # plain run_flow with resume_from and no run_id is not an uncapped resume either
    out = json.loads(tools.handle_run_flow({"path_or_name": str(flow_file),
                                            "resume_from": 1})[0].text)
    assert out["error"] == UNKNOWN_RUN("")


def test_run_id_is_bound_to_its_flow(flow_file, tmp_path):
    other = tmp_path / "o.yaml"
    other.write_text("name: other\nsteps:\n  - {tap: {label: Nope}, self_heal: false}\n")
    ctx = _call(flow_file)["recovery_context"]
    assert _call(other, recovery_context=ctx)["error"] == UNKNOWN_RUN(ctx["run_id"])


def test_fresh_run_does_not_reset_another_runs_counter(flow_file):
    a = _call(flow_file, max_iterations=1)["recovery_context"]
    assert _call(flow_file, recovery_context=a, max_iterations=1)["status"] == "needs_recovery"
    _call(flow_file, max_iterations=1)  # a second, fresh run of the same flow
    again = _call(flow_file, recovery_context=a, max_iterations=1)
    assert again["error"] == "recovery iteration cap reached"


def test_client_sent_state_is_not_trusted(flow_file):
    ctx = _call(flow_file, max_iterations=1)["recovery_context"]
    forged = dict(ctx, vars={"x": "evil"}, resume_state={"vars": {"x": "evil"},
                  "patches": [{"op": "remove_step", "step_index": 0}]}, iteration=-99)
    out = _call(flow_file, recovery_context=forged, max_iterations=10)
    assert out["status"] == "needs_recovery"
    assert "x" not in out["final_vars"] and not out.get("patched_steps")
    assert _call(flow_file, recovery_context=forged, max_iterations=10)["error"] == \
        "recovery iteration cap reached"  # cap fixed at creation (1), not by later args


def test_block_rerun_is_reported_and_counts_as_recovery(tmp_path, monkeypatch):
    p = tmp_path / "b.yaml"
    p.write_text("name: b\nsteps:\n  - retry:\n      times: 1\n      do:\n"
                 "        - {tap: {label: Flaky}, self_heal: false}\n")
    state = {"n": 0}

    def flaky(label):
        state["n"] += 1
        if state["n"] == 1:
            raise StepFailed("not yet")
        return {"label": label, "x": 0, "y": 0}

    monkeypatch.setattr(engine, "_tap_label", flaky)
    first = _call(p)
    assert first["recovery_context"]["resume_scope"] == "block"
    second = _call(p, recovery_context=first["recovery_context"])
    assert second["status"] == "passed_after_recovery" and second["recovered"]
    assert second["rerun_blocks"] == ["retry"]


def test_invalid_patch_is_failed_with_kind_test_patch(flow_file):
    first = _call(flow_file)
    out = _call(flow_file, recovery_context=first["recovery_context"],
                test_patch=[{"op": "set_assertion", "step_index": 1, "assertion": "x"}])
    assert out["status"] == "failed" and out["failure"]["kind"] == "test_patch"


def test_invalid_patch_keeps_the_run_resumable(flow_file):
    """A typo in test_patch must not cost the whole run: the same
    recovery_context can be resent with a corrected patch."""
    first = _call(flow_file)
    bad = _call(flow_file, recovery_context=first["recovery_context"],
                test_patch=[{"op": "skip_step", "index": 1}])  # wrong key
    assert bad["status"] == "failed"
    assert bad["failure"]["kind"] == "test_patch"
    assert bad["failure"]["resumable"] is True
    good = _call(flow_file, recovery_context=first["recovery_context"],
                 recovery_action={"action": "skip"})
    assert good["status"] == "passed_after_recovery"


def test_run_is_dropped_after_a_normal_terminal_result(flow_file):
    first = _call(flow_file)
    done = _call(flow_file, recovery_context=first["recovery_context"],
                 recovery_action={"action": "skip"})
    assert done["status"] == "passed_after_recovery"
    again = _call(flow_file, recovery_context=first["recovery_context"],
                  recovery_action={"action": "skip"})
    assert again["failure"]["kind"] == "recovery_run"


def test_resume_reuses_bound_inputs_from_the_run_record(tmp_path):
    p = tmp_path / "i.yaml"
    p.write_text("name: i\ninputs:\n  who: string\nsteps:\n"
                 "  - {tap: {label: Nope}, self_heal: false}\n"
                 "  - {log: {message: 'hi ${who}'}}\n")
    first = _call(p, inputs={"who": "ann"})
    assert first["status"] == "needs_recovery"
    second = _call(p, recovery_context=first["recovery_context"],
                   recovery_action={"action": "skip"})  # inputs omitted
    assert second["status"] == "passed_after_recovery"
    assert second["steps"][-1]["detail"] == "hi ann"


def test_vars_preserved_across_resume(monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "_capture", lambda var, label, attr="text":
                        {"var": var, "value": "42", "label": label})
    p = tmp_path / "v.yaml"
    p.write_text("name: v\nsteps:\n"
                 "  - capture: {var: amount, from: {label: Total}}\n"
                 "  - {tap: {label: Nope}, self_heal: false}\n"
                 "  - {log: {message: 'got ${amount}'}}\n")
    first = _call(p)
    assert first["recovery_context"]["vars"]["amount"] == "42"
    second = _call(p, recovery_context=first["recovery_context"],
                   recovery_action={"action": "skip"})
    assert second["status"] == "passed_after_recovery"
    assert second["steps"][-1]["detail"] == "got 42"
    assert second["final_vars"]["amount"] == "42"


def test_failure_in_block_says_whole_block_reruns(tmp_path):
    p = tmp_path / "b2.yaml"
    p.write_text("name: b2\nsteps:\n  - retry:\n      times: 1\n      do:\n"
                 "        - {tap: {label: Nope}, self_heal: false}\n")
    first = _call(p)
    assert first["recovery_context"]["resume_scope"] == "block"
    assert "re-runs the whole block" in first["_recovery_guidance"]["message"]


def test_self_heal_false_never_derives_scroll(monkeypatch):
    called = []
    monkeypatch.setattr(recovery, "execute_fallbacks",
                        lambda fbs, ctx: called.append(fbs) or [])
    engine.run_flow(FlowDef(name="f", steps=[
        {"tap": {"label": "Nope"}, "self_heal": False}]))
    assert called == [] or called == [[]]
    engine.run_flow(FlowDef(name="f", steps=[{"tap": {"label": "Nope"}}]))
    assert called[-1] == [{"type": "scroll_to", "label": "Nope"}]
