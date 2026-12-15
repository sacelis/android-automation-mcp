"""Flow robustness (#50): lease release after run_flow, atomic recovery cap,
run_id error message, get_view_xml cause, single validation pass."""

from __future__ import annotations

import json
import threading

import pytest

from android_automation import config, device as dev, recovery, tools, view_tree
from android_automation.flows import engine, library
from android_automation.flows.actions import StepFailed
from android_automation.flows.models import FlowDef, FlowResult

SERIAL = "EMU-TEST-50"

FLOW_YAML = """\
name: rob
steps:
  - {tap: {label: Home}, self_heal: false}
  - {tap: {label: Done}, self_heal: false}
"""

INVALID_YAML = "name: bad\nsteps:\n  - {tap: {label: X}, bogus_key: 1}\n"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Lease files under tmp, no device: taps are faked, artifacts go to tmp."""
    monkeypatch.setattr(config, "DEVICE_LEASES_DIR", tmp_path / "leases")
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path / "artifacts")
    monkeypatch.setattr(engine, "_tap_label", lambda label: {"label": label, "x": 1, "y": 2})
    yield
    dev.release_lease(SERIAL, unconditionally=True)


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
    p = tmp_path / "rob.yaml"
    p.write_text(FLOW_YAML)
    return p


def _payload(out):
    return json.loads(out[0].text)


def _lease_is_ours():
    return dev.lease_status(SERIAL)["is_ours"]


# ---- 1. lease released after run_flow ---------------------------------------

class _FakeFlowResult:
    def __init__(self, status="passed"):
        self._status = status

    def to_dict(self):
        return {"status": self._status, "ok": self._status == "passed"}


def _fake_run_that_leases(monkeypatch, outcome):
    """A run that acquires SERIAL through the real lease code, then ends as ``outcome``."""
    from android_automation import flows

    def fake_run(flow, **kw):
        lease = dev.acquire_lease(SERIAL, wait=False)
        assert lease["acquired"]
        if outcome == "raise":
            raise RuntimeError("device went away mid-run")
        return _FakeFlowResult(outcome)

    monkeypatch.setattr(flows, "run_flow", fake_run)


@pytest.mark.parametrize("outcome", ["passed", "failed", "error", "raise"])
def test_run_flow_releases_the_lease_it_acquired(monkeypatch, flow_file, outcome):
    _fake_run_that_leases(monkeypatch, outcome)
    assert not _lease_is_ours()
    tools.handle_run_flow({"path_or_name": str(flow_file)})
    assert not _lease_is_ours()
    assert not dev.lease_status(SERIAL)["leased"]


def test_run_flow_with_recovery_releases_the_lease(monkeypatch, flow_file):
    _fake_run_that_leases(monkeypatch, "needs_recovery")
    tools.handle_run_flow_with_recovery({"path_or_name": str(flow_file)})
    assert not _lease_is_ours()


def test_run_flow_keeps_a_lease_the_session_already_held(monkeypatch, flow_file):
    assert dev.acquire_lease(SERIAL, wait=False)["acquired"]
    _fake_run_that_leases(monkeypatch, "passed")
    tools.handle_run_flow({"path_or_name": str(flow_file)})
    assert _lease_is_ours()


def test_interactive_acquire_is_not_released_outside_a_run():
    assert dev.acquire_lease(SERIAL, wait=False)["acquired"]
    assert _lease_is_ours()


# ---- 2. atomic recovery cap --------------------------------------------------

def test_claim_iteration_is_atomic_under_concurrency():
    run = recovery.create_run("conc", cap=5)
    start = threading.Barrier(20)
    results: list[bool] = []
    lock = threading.Lock()

    def claim():
        start.wait()
        ok, _ = recovery.claim_iteration(run["id"], "conc")
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=claim) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    recovery.drop_run(run["id"])

    assert results.count(True) == 5
    assert run["iteration"] == 5
    assert run["exhausted"] is True


def test_claim_iteration_unknown_or_other_flow_claims_nothing():
    run = recovery.create_run("a", cap=2)
    assert recovery.claim_iteration("nope") == (False, None)
    assert recovery.claim_iteration(run["id"], "other") == (False, None)
    assert run["iteration"] == 0
    recovery.drop_run(run["id"])


# ---- 3. unknown run_id message -----------------------------------------------

def test_unknown_run_message_text():
    assert recovery.unknown_run_message("abc") == (
        "run_id 'abc' not found: the server restarted, the run expired "
        "(only the last 256 runs are kept), or it was started by another "
        "client/process. Recovery state is kept in this server's memory only; "
        "rerun the flow from the start."
    )


def test_resume_with_unknown_run_id_reports_the_message_and_keeps_kind():
    flow = FlowDef(name="rob", steps=[{"tap": {"label": "Home"}, "self_heal": False}])
    r = engine.run_flow(flow, resume_from=0, run_id="deadbeef", recovery=True)
    assert r.status == "failed"
    assert r.failure["cause"] == recovery.unknown_run_message("deadbeef")
    assert r.failure["kind"] == "recovery_run"


# ---- 4. get_view_xml keeps the underlying cause -------------------------------

class _FailingShell:
    def __init__(self, message):
        self.message = message
        self.calls = 0

    def shell(self, cmd, timeout=None):
        self.calls += 1
        raise RuntimeError(self.message)


def test_get_view_xml_error_carries_the_adb_text(monkeypatch):
    fake = _FailingShell("uiautomator: ERROR: could not get idle state")
    monkeypatch.setattr(view_tree, "get_device", lambda: fake)
    monkeypatch.setattr(view_tree.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError) as info:
        view_tree.get_view_xml()
    assert "could not get idle state" in str(info.value)
    assert "RuntimeError" in str(info.value)
    assert fake.calls == 3
    assert isinstance(info.value.__cause__, RuntimeError)


def test_get_view_xml_error_lists_every_attempt(monkeypatch):
    fake = _FailingShell("dump failed: disk full")
    monkeypatch.setattr(view_tree, "get_device", lambda: fake)
    monkeypatch.setattr(view_tree.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError) as info:
        view_tree.get_view_xml()
    msg = str(info.value)
    assert msg.count("dump failed: disk full") == 3
    assert "attempt 1" in msg and "attempt 3" in msg


# ---- 5. single validation pass -------------------------------------------------

@pytest.fixture
def validate_spy(monkeypatch):
    """Counts every validation pass a run makes (parser, handler path, engine)."""
    from android_automation.flows import parser
    calls = []

    def wrap(real):
        def spy(flow, *a, **kw):
            calls.append(flow.name)
            return real(flow, *a, **kw)
        return spy

    monkeypatch.setattr(parser, "validate_flow", wrap(parser.validate_flow))
    monkeypatch.setattr(engine, "validate_flow", wrap(engine.validate_flow))
    return calls


def test_run_flow_handler_validates_once(validate_spy, flow_file):
    out = _payload(tools.handle_run_flow({"path_or_name": str(flow_file)}))
    assert out["status"] == "passed"
    assert len(validate_spy) == 1


def test_run_flow_with_recovery_handler_validates_once(validate_spy, flow_file):
    out = _payload(tools.handle_run_flow_with_recovery({"path_or_name": str(flow_file)}))
    assert out["status"] == "passed"
    assert len(validate_spy) == 1


def test_engine_still_validates_when_not_told_it_is_validated(validate_spy):
    flow = FlowDef(name="rob", steps=[{"tap": {"label": "Home"}, "self_heal": False}])
    r = engine.run_flow(flow)
    assert r.status == "passed"
    assert len(validate_spy) == 1


def test_invalid_flow_keeps_the_same_error_and_validates_once(validate_spy, tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text(INVALID_YAML)
    expected = library.validate_flow_file(str(p))
    assert not expected["ok"] and "unknown keys ['bogus_key']" in expected["error"]
    validate_spy.clear()

    out = _payload(tools.handle_run_flow({"path_or_name": str(p)}))
    assert out["status"] == "invalid_flow" and out["ok"] is False
    assert out["error"] == expected["error"]
    assert len(validate_spy) == 1


def test_invalid_flow_engine_only_path_is_still_validated(validate_spy):
    r = engine.run_flow(FlowDef(name="bad", steps=[
        {"tap": {"label": "X"}, "bogus_key": 1}]))
    assert r.status == "invalid_flow"
    assert r.error == "step[0]: unknown keys ['bogus_key']"
    assert len(validate_spy) == 1
