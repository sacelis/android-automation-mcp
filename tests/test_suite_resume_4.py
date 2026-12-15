"""Issue #4: resuming a suite paused inside a piece, through the MCP entry points.

The resume is sent the way an MCP client sends it: `server.call_tool` (or the
tool handler) with the `recovery_context` of the paused result, plus a
`test_patch` op that targets a step inside the paused piece with `step_path`.
The fakes from test_flow_suite_78 stand in for the device.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from android_automation import server, tools
from test_flow_suite_78 import (  # noqa: F401  (fixtures reused from the suite tests)
    _fresh_run_store, device, suite_dir,
)

SUITE_RUN_FLOW = "run_flow_with_recovery"


def _mcp(arguments, name=SUITE_RUN_FLOW):
    """Call through server.call_tool, as the MCP host does, and parse the text result."""
    res = asyncio.run(server.call_tool(name, arguments))
    item = res.content[0] if hasattr(res, "content") else res[0]
    return json.loads(item["text"] if isinstance(item, dict) else item.text)


@pytest.fixture(autouse=True)
def _session(monkeypatch):
    monkeypatch.setattr(server, "_session_initialized", True)


def _paused(suite_dir, device, broken="B2"):
    """First call: piece B fails at `broken`; returns the paused result's recovery_context."""
    device.broken.add(broken)
    first = _mcp({"path_or_name": str(suite_dir / "suite.yaml"), "recovery": True})
    assert first["status"] == "needs_recovery"
    assert first["recovery_context"]["failed_step_path"] == [1, 1]
    device.broken.discard(broken)
    return first["recovery_context"]


def _patch(label, step_path=(1, 1)):
    return [{"op": "replace_step", "step_path": list(step_path),
             "step": {"tap": {"label": label}, "self_heal": False}}]


def test_resume_with_step_path_patch_starts_at_the_failed_piece_step(suite_dir, device):
    rc = _paused(suite_dir, device)
    second = _mcp({"path_or_name": str(suite_dir / "suite.yaml"),
                   "recovery_context": rc, "test_patch": _patch("B2 fixed")})

    assert second["ok"] is True and second["status"] == "passed_after_recovery"
    # Piece A (capture only) and B1 ran once: nothing before the failed step re-runs.
    assert device.captures == ["m"]
    assert device.taps == ["B1", "B2", "B2 fixed", "B3", "C1"]
    assert second["resume_from"] == 1
    assert second["patched_steps"] == [
        {"op": "replace_step", "step_path": [1, 1], "applied": "piece 1: replace_step[1]"}]


def test_resume_by_run_id_alone_still_resumes_at_the_paused_piece(suite_dir, device):
    # A client that sends the server's run_id but not the index (or the context
    # without failed_step_index) must not start the suite over.
    rc = _paused(suite_dir, device)
    rc.pop("failed_step_index")
    second = _mcp({"path_or_name": str(suite_dir / "suite.yaml"),
                   "recovery_context": rc, "test_patch": _patch("B2 fixed")})

    assert second["ok"] is True and second["status"] == "passed_after_recovery"
    assert device.captures == ["m"]
    assert device.taps == ["B1", "B2", "B2 fixed", "B3", "C1"]
    assert second["resume_from"] == 1


def test_run_id_alone_on_the_plain_run_flow_tool_resumes_too(suite_dir, device):
    rc = _paused(suite_dir, device)
    second = _mcp({"path_or_name": str(suite_dir / "suite.yaml"),
                   "run_id": rc["run_id"]}, name="run_flow")
    assert second["ok"] is True
    assert device.captures == ["m"]
    assert device.taps == ["B1", "B2", "B2", "B3", "C1"]  # the failed step is retried
    assert second["resume_from"] == 1


def test_unknown_run_id_fails_and_does_not_start_the_suite_over(suite_dir, device):
    _paused(suite_dir, device)
    bad = _mcp({"path_or_name": str(suite_dir / "suite.yaml"),
                "recovery_context": {"run_id": "0" * 32}})
    assert bad["status"] == "failed" and bad["ok"] is False
    assert "not found" in bad["error"]
    assert device.captures == ["m"] and device.taps == ["B1", "B2"]


def test_step_path_with_step_index_is_refused_and_the_run_is_kept(suite_dir, device):
    rc = _paused(suite_dir, device)
    bad_patch = [dict(_patch("B2 fixed")[0], step_index=1)]
    bad = _mcp({"path_or_name": str(suite_dir / "suite.yaml"),
                "recovery_context": rc, "test_patch": bad_patch})
    assert bad["failure"]["kind"] == "test_patch" and bad["failure"]["resumable"] is True
    assert "give step_path or step_index, not both" in bad["error"]
    ok = _mcp({"path_or_name": str(suite_dir / "suite.yaml"),
               "recovery_context": rc, "test_patch": _patch("B2 fixed")})
    assert ok["ok"] is True
    assert device.captures == ["m"]


def test_tool_schema_says_step_path_alone_for_suite_pieces():
    tools_list = asyncio.run(server.list_tools())
    for name in ("run_flow", SUITE_RUN_FLOW):
        tool = next(t for t in tools_list if t.name == name)
        text = json.dumps(tool.inputSchema["properties"]["test_patch"])
        assert "step_path [piece, step] alone" in text
        assert "replaces step_index" not in text
