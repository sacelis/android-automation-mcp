"""Inline `act` steps: normalization, failure reporting, and payload size (#6).

The engine is exercised for real where it is cheap (normalization + validation);
execution is stubbed so the tests stay device-free.
"""

from __future__ import annotations

import json

import pytest
from mcp.types import TextContent

from android_automation import tools
from android_automation.flows import engine
from android_automation.flows.inline import _normalize_step, steps_to_flow
from android_automation.flows.models import FlowResult, StepOutcome


# ── normalization ────────────────────────────────────────────────────────


def test_shorthands_become_flow_steps():
    assert _normalize_step({"tap_text": "Coca cola"}) == {"tap": {"label": "Coca cola"}}
    assert _normalize_step({"wait": 0.6}) == {"wait": {"seconds": 0.6}}
    assert _normalize_step({"press_key": "BACK"}) == {"press_key": {"key": "BACK"}}
    assert _normalize_step({"assert": "Total: $5.900"}) == {"assert": {"screen_has": "Total: $5.900"}}
    assert _normalize_step({"type": {"label": "Qty", "value": "2"}}) == {
        "set_text": {"label": "Qty", "value": "2"}}


def test_canonical_steps_pass_through():
    step = {"set_text": {"label": "Qty", "value": "2"}}
    assert _normalize_step(step) == step


def test_steps_to_flow_validates():
    flow, errors = steps_to_flow([{"tap_text": "A"}, {"wait": 0.2}])
    assert errors == []
    assert [s for s in flow.steps] == [{"tap": {"label": "A"}}, {"wait": {"seconds": 0.2}}]


def test_invalid_steps_are_reported_not_guessed():
    flow, errors = steps_to_flow([{"tap": {}}])  # tap without label
    assert errors and "label" in errors[0]
    _, errors2 = steps_to_flow([{"nonsense": 1}])
    assert errors2


def test_empty_or_malformed_input():
    assert steps_to_flow([])[1]
    assert steps_to_flow("not a list")[1]
    assert steps_to_flow([1, 2])[1]


# ── execution wiring ─────────────────────────────────────────────────────


@pytest.fixture()
def fake_engine(monkeypatch):
    """Replace the flow executor with a scripted result."""
    calls = {}
    # act reads the screen after the steps; keep that off the device (#63).
    monkeypatch.setattr("android_automation.analysis.describe_screen", lambda *a, **k: "**Screen:** X")

    def fake_run_flow(flow, *a, **kw):
        calls["flow"] = flow
        return FlowResult(
            name=flow.name,
            status="failed",
            steps=[
                StepOutcome(index=0, step_type="tap", status="passed", detail="tapped 'Coca cola'"),
                StepOutcome(index=1, step_type="set_text", status="failed", detail="field not found"),
            ],
        )

    monkeypatch.setattr(engine, "run_flow", fake_run_flow, raising=True)
    # tools.handle_act imports run_flow from .flows (the package re-exports it)
    import android_automation.flows as flows_pkg
    monkeypatch.setattr(flows_pkg, "run_flow", fake_run_flow, raising=True)
    monkeypatch.setattr(tools, "_act_screen", None, raising=False)
    return calls


def test_act_reports_each_step_and_skips_the_rest(fake_engine, monkeypatch):
    monkeypatch.setattr("android_automation.analysis.describe_screen", lambda *a, **k: "**Screen:** X")
    out = json.loads(tools.handle_act({
        "steps": [{"tap_text": "Coca cola"}, {"set_text": {"label": "Qty", "value": "2"}},
                  {"tap_text": "Pay"}],
    })[0].text)

    assert out["status"] == "failed"
    assert [s["ok"] for s in out["steps"]] == [True, False, False]
    assert out["steps"][2]["status"] == "skipped"
    assert out["failed"] == [1]
    assert out["steps"][1]["detail"] == "field not found"


def test_act_marks_steps_optional_when_not_stopping(fake_engine):
    tools.handle_act({"steps": [{"tap_text": "A"}], "stop_on_failure": False})
    assert fake_engine["flow"].steps[0].get("optional") is True


def test_act_clamps_waits_to_the_step_timeout(fake_engine):
    tools.handle_act({"steps": [{"wait": 300}], "step_timeout_s": 2})
    assert fake_engine["flow"].steps[0]["wait"]["seconds"] == 2


def test_act_rejects_empty_steps():
    out = json.loads(tools.handle_act({"steps": []})[0].text)
    assert out["status"] == "error"
    assert out["example"]


def test_act_returns_validation_errors():
    out = json.loads(tools.handle_act({"steps": [{"tap": {}}]})[0].text)
    assert out["status"] == "invalid_steps"
    assert out["errors"]


def test_act_payload_is_small(monkeypatch, fake_engine):
    """Six steps + screen summary must stay around a kilobyte, not ten."""
    monkeypatch.setattr("android_automation.analysis.describe_screen", lambda *a, **k: "**Screen:** X")
    six = [{"tap_text": f"item {i}"} for i in range(4)] + [{"wait": 0.3}, {"assert": "Total"}]
    out = tools.handle_act({"steps": six})[0].text
    assert len(out.encode()) <= 1500, len(out.encode())


def test_act_can_skip_the_screen_read(monkeypatch, fake_engine):
    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        return "should not run"

    monkeypatch.setattr("android_automation.analysis.describe_screen", boom)
    # A passing run: a failed step returns the screen even with "none" (#35).
    import android_automation.flows as flows_pkg
    monkeypatch.setattr(flows_pkg, "run_flow",
                        lambda flow, *a, **kw: FlowResult(name=flow.name, status="passed"))
    out = json.loads(tools.handle_act({"steps": [{"tap_text": "A"}], "return_screen": "none"})[0].text)
    assert "screen" not in out
    assert called["n"] == 0


def test_act_reports_self_healed_steps_like_run_flow(monkeypatch):
    def fake_run_flow(flow, *a, **kw):
        return FlowResult(
            name=flow.name, status="passed_after_recovery",
            steps=[StepOutcome(index=0, step_type="tap", status="passed",
                               detail="tapped 'A' (self-healed: scroll_to)", self_healed=True)],
            self_healed_steps=[{"index": 0, "path": "tap 'A'", "via": ["scroll_to"]}])

    import android_automation.flows as flows_pkg
    monkeypatch.setattr(flows_pkg, "run_flow", fake_run_flow, raising=True)
    out = json.loads(tools.handle_act({"steps": [{"tap_text": "A"}],
                                       "return_screen": "none"})[0].text)
    assert out["status"] == "passed_after_recovery" and out["recovered"] is True
    assert out["self_healed_steps"][0]["path"] == "tap 'A'"
