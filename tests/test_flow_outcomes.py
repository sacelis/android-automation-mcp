"""Flow outcome model (#36): pass/fail/error is unambiguous and says why.

The device is mocked at the action layer (`engine._tap_label` etc.), so the
real engine, nesting and result code run.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from mcp.types import CallToolResult, TextContent

from android_automation import config, recovery, server, tools
from android_automation.flows import assertions, engine, library
from android_automation.flows.actions import StepFailed
from android_automation.flows.models import FlowDef


def _tap(label, **extra):
    return {"tap": {"label": label}, "self_heal": False, **extra}


@pytest.fixture(autouse=True)
def device(monkeypatch, tmp_path):
    """Taps succeed except on labels containing 'Nope'."""
    calls = []

    def fake_tap(label):
        calls.append(label)
        if "Nope" in label:
            raise StepFailed(f"element '{label}' not found")
        return {"label": label, "x": 1, "y": 2}

    monkeypatch.setattr(engine, "_tap_label", fake_tap)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    return calls


def _run(steps, on_error=None, name="f", **kw):
    return engine.run_flow(FlowDef(name=name, steps=steps, on_error=on_error or []), **kw)


# -- top-level outcome -----------------------------------------------------


def test_failed_flow_is_failed_with_boolean_and_failure_details():
    r = _run([_tap("Home"), _tap("Nope Label")])
    d = r.to_dict()
    assert d["status"] == "failed" and d["ok"] is False
    assert d["error"] == "element 'Nope Label' not found"
    assert d["failure"]["index"] == 1
    assert d["failure"]["action"] == "tap"
    assert d["failure"]["label"] == "Nope Label"
    assert d["failure"]["cause"] == "element 'Nope Label' not found"
    assert d["failure"]["path"] == "tap 'Nope Label'"
    assert d["recovery_context"] is None
    assert "needs_recovery" not in json.dumps(d)


def test_clean_pass_is_ok_without_failure():
    d = _run([_tap("Home")]).to_dict()
    assert d["status"] == "passed" and d["ok"] is True
    assert "failure" not in d and d["optional_failures"] == 0


def test_recovery_is_opt_in(monkeypatch):
    monkeypatch.setattr(recovery, "build_recovery_context",
                        lambda **kw: recovery.RecoveryContext(**kw))
    r = _run([_tap("Home"), _tap("Nope")], recovery=True)
    assert r.status == "needs_recovery" and r.ok is False
    assert r.recovery_context["failed_step_index"] == 1
    assert r.failure["cause"] == "element 'Nope' not found"


# -- nested propagation ----------------------------------------------------


def test_use_if_tap_reports_innermost_cause_and_path(monkeypatch):
    login = FlowDef(name="login", steps=[
        {"if": {"condition": {"element": "x"}, "then": [_tap("Nope Button")]}}])
    monkeypatch.setattr(library, "load_flow", lambda target: login)
    monkeypatch.setattr(assertions, "evaluate_condition", lambda c, ctx: (True, "found"))

    d = _run([_tap("Home"), {"use": {"flow": "login"}}]).to_dict()

    assert d["status"] == "failed"
    f = d["failure"]
    assert f["path"] == "use:login > if > tap 'Nope Button'"
    assert f["action"] == "tap" and f["label"] == "Nope Button"
    assert f["cause"] == "element 'Nope Button' not found"
    assert f["index"] == 1                      # top-level step
    assert f["step_path"] == [1, 0, 0]
    assert "not found" in d["error"]
    # the failing block keeps its children (no more `children: []`)
    use = d["steps"][1]
    assert use["status"] == "failed" and use["children"]
    assert use["children"][0]["children"][0]["detail"] == "element 'Nope Button' not found"


def test_if_failure_reports_step_cause_not_the_condition(monkeypatch):
    monkeypatch.setattr(assertions, "evaluate_condition", lambda c, ctx: (True, "element 'Bills': found"))
    r = _run([{"if": {"condition": {"element": "Bills"}, "then": [_tap("Nope")]}}])
    assert r.failure["cause"] == "element 'Nope' not found"
    assert r.failure["path"] == "if > tap 'Nope'"
    assert "Bills" not in r.failure["cause"]


def test_repeat_failure_reports_inner_step():
    r = _run([{"repeat": {"times": 2, "do": [_tap("Nope")]}}])
    assert r.failure["path"] == "repeat > tap 'Nope'"
    assert r.failure["cause"] == "element 'Nope' not found"
    assert r.steps[0].children  # not []


def test_retry_failure_reports_inner_step(device):
    r = _run([{"retry": {"times": 2, "do": [_tap("Nope")]}}])
    assert r.failure["path"] == "retry > tap 'Nope'"
    assert r.failure["cause"] == "element 'Nope' not found"
    assert device.count("Nope") == 2


def test_retry_that_recovers_passes(monkeypatch):
    state = {"n": 0}

    def flaky(label):
        state["n"] += 1
        if state["n"] < 2:
            raise StepFailed("flaky")
        return {"label": label, "x": 0, "y": 0}

    monkeypatch.setattr(engine, "_tap_label", flaky)
    r = _run([{"retry": {"times": 3, "do": [_tap("Go")]}}])
    assert r.status == "passed"


def test_failed_sub_flow_without_detail_still_names_it(monkeypatch):
    monkeypatch.setattr(library, "load_flow",
                        lambda t: FlowDef(name="deep", steps=[{"use": {"flow": "deep"}}]))
    r = _run([{"use": {"flow": "deep"}}])
    assert r.status == "error"           # nesting limit
    assert "nesting exceeded" in r.failure["cause"]
    assert r.failure["path"].startswith("use:deep > use:deep")


# -- on_error --------------------------------------------------------------


def test_on_error_runs_and_is_reported_separately(device):
    r = _run([_tap("Nope")], on_error=[_tap("Cleanup")])
    d = r.to_dict()
    assert "Cleanup" in device
    assert d["status"] == "failed" and d["ok"] is False
    assert d["on_error"]["ran"] is True and d["on_error"]["ok"] is True
    assert [s["step_type"] for s in d["on_error"]["steps"]] == ["tap"]
    assert len(d["steps"]) == 1                    # not mixed into the main steps


def test_failing_on_error_never_turns_failure_into_pass():
    d = _run([_tap("Nope")], on_error=[_tap("Nope Cleanup")]).to_dict()
    assert d["status"] == "failed" and d["ok"] is False
    assert d["on_error"]["ok"] is False
    assert d["on_error"]["failure"]["label"] == "Nope Cleanup"
    assert d["failure"]["label"] == "Nope"          # the main failure stays primary


def test_on_error_does_not_run_on_pass(device):
    d = _run([_tap("Home")], on_error=[_tap("Cleanup")]).to_dict()
    assert "Cleanup" not in device and "on_error" not in d


def test_on_error_sees_flow_error_vars():
    r = _run([_tap("Nope")], on_error=[{"log": {"message": "cause=${flow_error_cause}"}}])
    assert r.on_error_steps[0].detail == "cause=element 'Nope' not found"


# -- optional failures -----------------------------------------------------


def test_optional_failure_is_visible_at_top_level():
    d = _run([_tap("Nope", optional=True), _tap("Home")]).to_dict()
    assert d["ok"] is True
    assert d["status"] == "passed_with_failures"
    assert d["optional_failures"] == 1
    assert d["optional_failure_details"][0]["label"] == "Nope"
    assert "failure" not in d


def test_nested_optional_failure_surfaces_with_path(monkeypatch):
    monkeypatch.setattr(library, "load_flow", lambda t: FlowDef(
        name="sub", steps=[_tap("Nope Inner", optional=True)]))
    r = _run([{"use": {"flow": "sub"}}])
    assert r.status == "passed_with_failures"
    assert r.optional_failures[0]["path"] == "use:sub > tap 'Nope Inner'"
    assert r.optional_failures[0]["index"] == 0


# -- device loss -----------------------------------------------------------


def test_hung_step_ends_in_bounded_error(monkeypatch, device):
    release = threading.Event()
    monkeypatch.setattr(config, "FLOW_STEP_TIMEOUT_S", 0.2)

    def hang(label):
        release.wait(30)
        return {"label": label, "x": 0, "y": 0}

    monkeypatch.setattr(engine, "_tap_label", hang)
    started = time.time()
    r = _run([_tap("Home", optional=True), _tap("After")], on_error=[{"log": {"message": "cleanup"}}])
    release.set()

    assert time.time() - started < 5
    assert r.status == "error" and r.ok is False
    assert r.failure["kind"] == "device_unreachable"
    assert "device unreachable" in r.error
    assert len(r.steps) == 1                       # optional does not mask device loss; no later steps
    assert not r.on_error_ran
    assert r.to_dict()["on_error"] == {"ran": False, "skipped_reason": "device_unreachable"}


def test_device_loss_inside_nested_block_is_an_error(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(config, "FLOW_STEP_TIMEOUT_S", 0.2)
    monkeypatch.setattr(engine, "_tap_label", lambda label: release.wait(30))
    r = _run([{"retry": {"times": 3, "do": [_tap("Home")]}}])
    release.set()
    assert r.status == "error"
    assert r.failure["path"] == "retry > tap 'Home'"
    assert r.failure["kind"] == "device_unreachable"


def test_step_budget_includes_declared_waits():
    base = config.FLOW_STEP_TIMEOUT_S
    assert engine._step_budget("wait", {"seconds": 30}) == base + 30
    assert engine._step_budget("wait_until", {"timeout_s": 40}) == base + 40
    assert engine._step_budget("tap", {"label": "x"}) == base


# -- MCP surface -----------------------------------------------------------


def _text(d):
    return [TextContent(type="text", text=json.dumps(d))]


@pytest.mark.parametrize("payload,failed", [
    ({"status": "failed", "ok": False}, True),
    ({"status": "error", "ok": False}, True),
    ({"status": "invalid_flow", "ok": False}, True),
    ({"status": "passed", "ok": True}, False),
    ({"status": "passed_with_failures", "ok": True}, False),
    ({"status": "needs_recovery", "ok": False}, False),
])
def test_is_error_only_for_failed_flows(payload, failed):
    assert server._flow_result_failed("run_flow", _text(payload)) is failed
    assert server._flow_result_failed("tap", _text(payload)) is False


def test_call_tool_sets_is_error_for_failed_flow(monkeypatch):
    from android_automation import device as dev
    monkeypatch.setattr(dev, "cached_activity", lambda: "")  # no live foreground lookup (#63)
    monkeypatch.setitem(server.HANDLERS, "run_flow",
                        (lambda a: _text({"status": "failed", "ok": False}), []))
    monkeypatch.setattr(server, "_session_initialized", True)
    res = asyncio.run(server.call_tool("run_flow", {}))
    assert isinstance(res, CallToolResult) and res.isError is True

    monkeypatch.setitem(server.HANDLERS, "run_flow",
                        (lambda a: _text({"status": "passed", "ok": True}), []))
    res = asyncio.run(server.call_tool("run_flow", {}))
    assert isinstance(res, list)


def test_handler_is_plain_unless_recovery_requested(monkeypatch):
    seen = {}

    def fake_run(flow, **kw):
        seen.update(kw)
        return engine.run_flow(FlowDef(name="x", steps=[]))

    import android_automation.flows as flows_pkg
    monkeypatch.setattr(flows_pkg, "run_flow", fake_run)
    monkeypatch.setattr(flows_pkg, "validate_flow_file", lambda t: {"ok": True})
    monkeypatch.setattr(flows_pkg, "load_flow", lambda t: FlowDef(name="x"))

    tools.handle_run_flow({"path_or_name": "x"})
    assert seen["recovery"] is False
    tools.handle_run_flow({"path_or_name": "x", "resume_from": 2})
    assert seen["recovery"] is True


def test_invalid_flow_payload_has_ok_false(monkeypatch):
    import android_automation.flows as flows_pkg
    monkeypatch.setattr(flows_pkg, "validate_flow_file", lambda t: {"ok": False, "error": "bad"})
    out = json.loads(tools.handle_run_flow({"path_or_name": "x"})[0].text)
    assert out["status"] == "invalid_flow" and out["ok"] is False
