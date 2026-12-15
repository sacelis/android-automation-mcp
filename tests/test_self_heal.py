"""Self-healing: derived fallbacks, skip-resume, and actionable recovery context (#19).

These tests exercise the shared selection logic plus the flow engine's wiring.
"""

from __future__ import annotations

import pytest

from android_automation import recovery
from android_automation.flows import engine
from android_automation.flows.actions import StepFailed
from android_automation.flows.context import FlowContext
from android_automation.flows.models import FlowDef, FlowResult, StepOutcome


# ── derived fallbacks ────────────────────────────────────────────────────


def test_tap_gets_scroll_only():
    # The engine retries the tap itself after a fallback succeeds, so the
    # fallback must not tap — that would be a double tap on a non-idempotent
    # target.
    assert recovery.derive_fallbacks("tap", {"label": "Pay"}) == [
        {"type": "scroll_to", "label": "Pay"}]


def test_tap_without_label_gets_nothing():
    assert recovery.derive_fallbacks("tap", {}) == []


def test_tap_any_scrolls_each_candidate():
    got = recovery.derive_fallbacks("tap_any", {"labels": ["A", "B", "C", "D"]})
    assert [f["label"] for f in got] == ["A", "B", "C"]


def test_set_text_scrolls_without_tapping():
    assert recovery.derive_fallbacks("set_text", {"label": "Qty", "value": "2"}) == [
        {"type": "scroll_to", "label": "Qty"}]


@pytest.mark.parametrize("action", ["assert", "wait_until", "scroll_to"])
def test_settling_actions_wait_then_retry(action):
    assert recovery.derive_fallbacks(action, {"screen_has": "Total"}) == [
        {"type": "wait", "seconds": 0.5}]


@pytest.mark.parametrize("action", ["wait", "log", "screenshot", "capture", "press_key"])
def test_actions_that_cannot_heal_get_nothing(action):
    assert recovery.derive_fallbacks(action, {"key": "BACK"}) == []


def test_derived_fallbacks_never_act_on_the_users_behalf():
    """A derived fallback only prepares; the engine retries the real action."""
    cases = [("tap", {"label": "Pay"}),
             ("tap_any", {"labels": ["A", "B"]}),
             ("set_text", {"label": "Qty", "value": "2"})]
    for action, cfg in cases:
        for fallback in recovery.derive_fallbacks(action, cfg):
            assert not fallback.get("tap"), f"{action} fallback would double-act: {fallback}"


# ── parser acceptance ────────────────────────────────────────────────────


def test_parser_accepts_self_heal_goal_and_hint():
    from android_automation.flows.parser import parse_flow

    flow = parse_flow("""
name: heal_check
steps:
  - tap_any:
      labels: [A, B]
    self_heal: false
    goal: Pick one
    hint: try A then B
""")
    assert flow.steps[0]["self_heal"] is False
    assert flow.steps[0]["goal"] == "Pick one"
    assert flow.steps[0]["hint"] == "try A then B"


# ── resume semantics ─────────────────────────────────────────────────────


def test_no_resume_means_start_at_zero():
    assert recovery.resolve_resume_index(None, None) is None
    assert recovery.resolve_resume_index(None, {"action": "skip"}) is None


def test_recovery_action_retries_the_failed_step():
    assert recovery.resolve_resume_index(3, {"action": "tap"}) == 3


def test_skip_moves_past_the_failed_step():
    assert recovery.resolve_resume_index(3, {"action": "skip"}) == 4
    assert recovery.resolve_resume_index(3, {"action": "SKIP"}) == 4


# ── engine wiring ────────────────────────────────────────────────────────


@pytest.fixture()
def flow_ctx():
    return FlowContext({})


def _always_fail(action, cfg, ctx, run_dir, depth):
    raise StepFailed(f"{action}: not found")


def test_failed_tap_self_heals_and_reports_it(monkeypatch, flow_ctx, tmp_path):
    seen = {}
    calls = {"n": 0}

    def dispatch(action, cfg, ctx, run_dir, depth):
        calls["n"] += 1
        if calls["n"] == 1:
            raise StepFailed("tap: 'Pay' not found")
        return "tapped 'Pay' at (1,2)", {}, []

    def try_fallbacks(fallbacks, action, cfg, ctx):
        seen["fallbacks"] = fallbacks
        return [f"{fallbacks[0]['type']}({fallbacks[0]}) -> ok"]

    monkeypatch.setattr(engine, "_dispatch", dispatch)
    monkeypatch.setattr(engine, "_try_fallbacks", try_fallbacks)

    outcome, failed, _ = engine._run_step(
        {"tap": {"label": "Pay"}}, 0, flow_ctx, tmp_path, 0)

    assert failed is False
    assert outcome.status == "passed"
    assert "self-healed: scroll_to" in outcome.detail
    assert seen["fallbacks"] == [{"type": "scroll_to", "label": "Pay"}]


def test_explicit_fallbacks_win(monkeypatch, flow_ctx, tmp_path):
    seen = {}
    monkeypatch.setattr(engine, "_dispatch", _always_fail)

    def try_fallbacks(fallbacks, action, cfg, ctx):
        seen["fallbacks"] = fallbacks
        return ["wait(1) -> ok"]

    monkeypatch.setattr(engine, "_try_fallbacks", try_fallbacks)
    engine._run_step({"tap": {"label": "Pay"}, "fallbacks": [{"type": "wait", "seconds": 1}]},
                     0, flow_ctx, tmp_path, 0)
    assert seen["fallbacks"] == [{"type": "wait", "seconds": 1}]


def test_self_heal_false_opts_out(monkeypatch, flow_ctx, tmp_path):
    seen = {}
    monkeypatch.setattr(engine, "_dispatch", _always_fail)

    def try_fallbacks(fallbacks, action, cfg, ctx):
        seen["fallbacks"] = fallbacks
        return []

    monkeypatch.setattr(engine, "_try_fallbacks", try_fallbacks)
    outcome, failed, _ = engine._run_step(
        {"tap": {"label": "Pay"}, "self_heal": False}, 0, flow_ctx, tmp_path, 0)
    assert seen["fallbacks"] == []
    assert failed is True and outcome.status == "failed"


def test_skip_resumes_after_the_failed_step_and_reports_it(monkeypatch):
    captured = {}

    def fake_run_steps(steps, ctx, run_dir, depth, recovery_fn=None, start_from=None, **kw):
        captured["start_from"] = start_from
        return [], False, None

    monkeypatch.setattr(engine, "_run_steps", fake_run_steps)
    flow = FlowDef(name="f", steps=[
        {"tap": {"label": "A"}},
        {"tap": {"label": "B"}},
        {"tap": {"label": "C"}},
    ])

    from android_automation import recovery as _rec
    run = _rec.create_run("f", 5)
    result = engine.run_flow(flow, resume_from=1, run_id=run["id"],
                             recovery_action={"action": "skip"})

    assert captured["start_from"] == 2
    assert result.steps[0].status == "skipped"
    assert result.steps[0].index == 1
    assert result.status == "passed_after_recovery"


def test_recovery_context_carries_goal_element_and_remaining_steps(monkeypatch, flow_ctx, tmp_path):
    monkeypatch.setattr(engine, "_run_step", lambda step, i, ctx, d, depth: (
        StepOutcome(index=i, step_type="tap", status="failed", detail="nope"), True, ["wait(0.5) -> nope"]))
    monkeypatch.setattr(recovery, "build_recovery_context",
                        lambda **kw: recovery.RecoveryContext(**kw))

    steps = [
        {"tap": {"label": "A"}},
        {"tap": {"label": "Pay"}, "goal": "Pay the order", "hint": "bottom bar"},
        {"set_text": {"label": "Qty", "value": "2"}},
        {"assert": {"screen_has": "Total"}},
    ]
    outcomes, failed, ctx = engine._run_steps(steps, flow_ctx, tmp_path, 0, start_from=1)

    assert failed is True
    assert ctx.failed_step_index == 1
    assert ctx.step_goal == "Pay the order"
    assert ctx.step_hint == "bottom bar"
    assert ctx.element["label"] == "Pay"
    assert len(ctx.remaining_steps) == 2
    assert ctx.remaining_steps[0].startswith("set_text")
    assert ctx.prior_attempts == [{"kind": "fallback", "result": "wait(0.5) -> nope"}]
