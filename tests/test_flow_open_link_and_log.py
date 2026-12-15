"""`open_link` and `assert_log` steps, against a fake device."""

from __future__ import annotations

import json
import shlex

import pytest

from android_automation import tools
from android_automation.flows import actions, run_flow
from android_automation.flows.inline import steps_to_flow
from android_automation.flows.models import FlowDef
from android_automation.flows.parser import parse_flow, validate_flow

AM_OK = ("Starting: Intent { act=android.intent.action.VIEW dat=myapp://flags/... }\n"
         "Status: ok\nActivity: com.example.app/.ExceptionActivity\nComplete\n")
START = "1700000000.500"


def line(ts, tag, message, pid=100):
    return f"   {ts}  {pid}  {pid} I {tag:<8}: {message}\n"


class FakeDevice:
    """Records shell commands; answers date, logcat, pidof and am."""

    def __init__(self):
        self.cmds = []
        self.log = ""
        self.pid = "100\n"
        self.am = AM_OK

    def shell(self, cmd, timeout=None):
        self.cmds.append(cmd)
        if cmd.startswith("date "):
            return "1700000000.500123456\n"
        if cmd.startswith("logcat "):
            return "--------- beginning of main\n" + self.log
        if cmd.startswith("pidof "):
            return self.pid
        if cmd.startswith("am start"):
            return self.am
        return ""


@pytest.fixture
def dev(monkeypatch):
    d = FakeDevice()
    monkeypatch.setattr(actions, "_device", lambda: d)
    monkeypatch.setattr(actions, "LOG_POLL_S", 0.01)
    return d


def _run(*steps):
    return run_flow(FlowDef(name="t", steps=list(steps)))


def test_both_forms_validate_and_normalise():
    steps = [{"open_link": "myapp://a"}, {"assert_log": r"200 \d+ms$"},
             {"open_link": {"uri": "myapp://a", "package": "com.example.app"}},
             {"assert_log": {"pattern": "x", "tag": "OkHttp", "timeout_s": 3}}]
    assert validate_flow(FlowDef(name="t", steps=steps)) == []
    assert steps[0] == {"open_link": {"uri": "myapp://a"}}
    flow, errors = steps_to_flow([{"open_link": "myapp://a"}, {"assert_log": "x"}])
    assert errors == [] and flow.steps[1] == {"assert_log": {"pattern": "x"}}
    assert parse_flow("name: f\nsteps:\n  - open_link: 'myapp://a'\n").steps


@pytest.mark.parametrize("step", [
    {"open_link": {}}, {"open_link": ""}, {"assert_log": {}}, {"assert_log": "("},
])
def test_bad_steps_are_rejected(step):
    assert validate_flow(FlowDef(name="t", steps=[step]))


def test_open_link_quotes_the_uri(dev):
    uri = "myapp://flags?a=1&b=it's `id`;x y"
    result = _run({"open_link": {"uri": uri, "package": "com.example.app"}})
    assert result.status == "passed", result.error
    words = shlex.split(dev.cmds[0])
    assert words[:6] == ["am", "start", "-W", "-a", "android.intent.action.VIEW", "-d"]
    assert words[6:8] == [uri, "com.example.app"]
    assert "ExceptionActivity" in result.steps[0].detail   # a name is not an error


@pytest.mark.parametrize("output,cause", [
    ("Starting: Intent { dat=nope:// }\nError: Activity not started, unable to resolve Intent "
     "{ act=android.intent.action.VIEW dat=nope://?token=abc }\n", "nothing handles the link"),
    ("java.lang.SecurityException: Permission Denial: starting Intent { dat=nope://?token=abc }\n",
     "SecurityException"),
])
def test_open_link_failures(dev, output, cause):
    dev.am = output
    result = _run({"open_link": "nope://?token=abc"})
    assert result.status == "failed"
    assert cause in result.error and "token=abc" not in result.error
    assert len([c for c in dev.cmds if c.startswith("am ")]) == 1   # never repeated


def test_assert_log_counts_without_leaking_lines(dev):
    dev.log = (line("1700000000.100", "OkHttp", "<-- 200 old private-value")
               + line("1700000001.000", "OkHttp", "<-- 200 private-value")
               + line("1700000002.000", "OkHttp", "<-- 200 again")
               + line("1700000002.000", "Other", "<-- 200 other tag")
               + line("1700000002.000", "OkHttp", "<-- 200 other process", pid=999))
    result = _run({"assert_log": {"pattern": "<-- 200", "tag": "OkHttp",
                                  "package": "com.example.app"}})
    assert result.status == "passed", result.error
    assert result.steps[0].detail == "assert_log ok — 2 line(s) matched /<-- 200/"
    assert "private-value" not in json.dumps(result.to_dict())
    assert f"logcat -d -v epoch -t {START}" in dev.cmds
    assert not any("logcat -c" in c for c in dev.cmds)


def test_assert_log_ignores_older_lines_and_fails_with_count(dev):
    dev.log = line("1700000000.100", "OkHttp", "<-- 200 private-value")
    result = _run({"assert_log": {"pattern": "<-- 200", "timeout_s": 0.03}})
    assert result.status == "failed"
    assert "0 lines matched /<-- 200/" in result.error
    assert "private-value" not in json.dumps(result.to_dict())
    assert len([c for c in dev.cmds if c.startswith("date ")]) == 1


def test_assert_log_waits_for_the_line(dev, monkeypatch):
    def arrive(_):
        dev.log = line("1700000001.000", "OkHttp", "<-- 200")
    monkeypatch.setattr(actions.time, "sleep", arrive)
    assert _run({"assert_log": "OkHttp: <-- 200"}).status == "passed"


def test_start_time_is_the_outer_flow_start(dev, tmp_path):
    (tmp_path / "piece.yaml").write_text(
        "name: piece\nsteps:\n  - assert_log: {pattern: ok, timeout_s: 0.03}\n")
    main = tmp_path / "main.yaml"
    main.write_text("name: main\nsteps:\n  - use: {flow: piece.yaml}\n  - assert_log: ok\n")
    dev.log = line("1700000001.000", "App", "ok")
    result = run_flow(parse_flow(main.read_text(), source=str(main)))
    assert result.status == "passed", result.error
    assert len([c for c in dev.cmds if c.startswith("date ")]) == 1


def test_no_device_clock_read_without_assert_log(dev):
    assert _run({"log": {"message": "hi"}}).status == "passed"
    assert dev.cmds == []


def test_unreadable_clock_fails_instead_of_reading_old_lines(monkeypatch, dev):
    monkeypatch.setattr("android_automation.flows.engine._device_time", lambda: None)
    result = _run({"assert_log": "x"})
    assert "device time" in result.error


def test_act_clamps_the_log_wait(dev):
    out = json.loads(tools.handle_act({
        "steps": [{"assert_log": "nope"}], "step_timeout_s": 0.03,
        "return_screen": "none"})[0].text)
    assert out["status"] == "failed"
    assert out["steps"][0]["detail"].startswith("assert_log: 0 lines matched /nope/ within 0.03s")
