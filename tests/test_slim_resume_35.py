"""Issue #35: a paused run is resumed with ``recovery_context: {run_id}`` only.

The fakes from test_flow_suite_78 stand in for the device; calls go through
``server.call_tool``, as an MCP client sends them.
"""

from __future__ import annotations

import json

import pytest

from android_automation import recovery
from test_flow_suite_78 import (  # noqa: F401  (fixtures reused from the suite tests)
    _fresh_run_store, device, suite_dir,
)
from test_suite_resume_4 import _mcp, _patch, _session  # noqa: F401

PLAIN = """\
name: plain
inputs:
  who: {required: true}
steps:
  - {tap: {label: "A-${who}"}, self_heal: false}
  - {tap: {label: B2}, self_heal: false}
  - {tap: {label: C}, self_heal: false}
"""


@pytest.fixture
def plain(tmp_path):
    p = tmp_path / "plain.yaml"
    p.write_text(PLAIN, encoding="utf-8")
    return p


def _pause(path, device, broken="B2", **kw):
    device.broken.add(broken)
    first = _mcp({"path_or_name": str(path), "recovery": True, **kw})
    assert first["status"] == "needs_recovery"
    device.broken.discard(broken)
    return first


def _minimal(first):
    return {"run_id": first["recovery_context"]["run_id"]}


def _outcome(report):
    """A result without timings and per-run paths."""
    def strip(v):
        if isinstance(v, dict):
            return {k: strip(x) for k, x in v.items() if k not in ("elapsed_s", "artifacts_dir")}
        return [strip(x) for x in v] if isinstance(v, list) else v
    return strip(report)


@pytest.mark.parametrize("extra", [
    {},
    {"recovery_action": {"action": "skip"}},
    {"recovery_action": {"action": "wait", "params": {}}},
    {"test_patch": [{"op": "skip_step", "step_index": 2}]},
])
@pytest.mark.parametrize("tool", ["run_flow_with_recovery", "run_flow"])
def test_minimal_and_full_context_give_the_same_outcome(plain, device, tool, extra):
    results, taps = [], []
    for minimal in (False, True):
        device.taps.clear()
        first = _pause(plain, device, inputs={"who": "ana"})
        rc = _minimal(first) if minimal else first["recovery_context"]
        results.append(_mcp({"path_or_name": str(plain), "recovery_context": rc, **extra},
                            name=tool))
        taps.append(list(device.taps))
    assert _outcome(results[0]) == _outcome(results[1])
    assert taps[0] == taps[1]
    assert results[1]["status"] == "passed_after_recovery" or not extra
    assert results[1]["ok"] is True and results[1]["resume_from"] == 1
    assert "A-ana" in taps[1] and taps[1].count("A-ana") == 1  # inputs come from the record


def test_minimal_resume_of_a_suite_piece_with_a_step_path_patch(suite_dir, device):
    first = _pause(suite_dir / "suite.yaml", device)
    second = _mcp({"path_or_name": str(suite_dir / "suite.yaml"),
                   "recovery_context": _minimal(first), "test_patch": _patch("B2 fixed")})
    assert second["ok"] is True and second["status"] == "passed_after_recovery"
    assert second["resume_from"] == 1
    assert device.captures == ["m"]
    assert device.taps == ["B1", "B2", "B2 fixed", "B3", "C1"]


@pytest.mark.parametrize("condition, index", [("starts_on", -1), ("ends_on", 1)])
def test_minimal_resume_of_a_screen_condition_failure(tmp_path, device, condition, index):
    p = tmp_path / "cond.yaml"
    wait = ", timeout_s: 0.01" if condition == "ends_on" else ""
    p.write_text(f"name: cond\n{condition}: {{element: Bills{wait}}}\n"
                 "steps:\n  - {tap: {label: Go}, self_heal: false}\n", encoding="utf-8")
    first = _mcp({"path_or_name": str(p), "recovery": True})
    assert first["recovery_context"]["failed_step_index"] == index
    second = _mcp({"path_or_name": str(p), "recovery_context": _minimal(first),
                   "recovery_action": {"action": "skip"}})
    assert second["status"] == "passed_after_recovery"
    assert second["skipped_steps"] == [condition] and device.taps == ["Go"]


def test_guidance_carries_a_ready_to_send_minimal_resume(plain, device, tmp_path):
    first = _pause(plain, device, inputs={"who": "ana"})
    guidance = first["_recovery_guidance"]
    assert guidance["next_call_args"] == {"path_or_name": str(plain),
                                          "recovery_context": _minimal(first)}
    second = _mcp(dict(guidance["next_call_args"]))
    assert second["status"] == "passed"
    # artifacts_dir is per call (not in the run record), so it is carried when given.
    again = _pause(plain, device, inputs={"who": "ana"}, artifacts_dir=str(tmp_path / "a"))
    args = again["_recovery_guidance"]["next_call_args"]
    assert args["artifacts_dir"] == str(tmp_path / "a")


@pytest.mark.parametrize("how", ["unknown", "evicted"])
def test_minimal_resume_of_a_missing_run_fails_clearly(plain, device, how):
    first = _pause(plain, device, inputs={"who": "ana"})
    rc = _minimal(first)
    if how == "unknown":
        rc = {"run_id": "0" * 32}
    else:
        recovery.drop_run(rc["run_id"])
    device.taps.clear()
    out = _mcp({"path_or_name": str(plain), "recovery_context": rc})
    assert out["status"] == "failed" and out["ok"] is False
    assert out["failure"]["kind"] == "recovery_run"
    assert out["error"] == recovery.unknown_run_message(rc["run_id"])
    assert device.taps == []  # it never starts the flow over
    assert json.dumps(out)
