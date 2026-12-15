"""Flows as linked pieces (#77): one flows folder, starts_on/ends_on, outputs,
the launch step, the size and wiring warnings, list_flows, new_flow.

The device is faked at the boundary: the UI tree comes from a counted fake,
taps/captures/launches are stubs. The real engine, parser, library and result
code run.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from mcp.types import TextContent

from android_automation import config, device, recovery, resolver, tools
from android_automation.flows import engine, library, parser
from android_automation.flows.models import FlowDef
from android_automation.flows.context import FlowContext
from android_automation.flows.parser import parse_flow


def _node(text="", desc="", clickable="false", bounds="[0,0][100,50]"):
    return (f"<node text='{text}' content-desc='{desc}' class='android.widget.TextView' "
            f"clickable='{clickable}' bounds='{bounds}' resource-id=''/>")


def _xml(*labels):
    return "<?xml version='1.0'?><hierarchy>" + "".join(_node(text=t) for t in labels) + "</hierarchy>"


class Screen:
    """A fake device screen: counts UI dumps and returns the labels set on it."""

    def __init__(self, *labels):
        self.labels = list(labels)
        self.dumps = 0

    def __call__(self):
        self.dumps += 1
        return _xml(*self.labels)


@pytest.fixture
def screen(monkeypatch):
    s = Screen("Home")
    monkeypatch.setattr(resolver, "get_view_xml", s)
    monkeypatch.setattr(recovery, "build_recovery_context",
                        lambda error, failed_action="", failed_label="", fallbacks_tried=None:
                        recovery.RecoveryContext(failed_action=failed_action,
                                                 failed_label=failed_label, error=error))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return s


@pytest.fixture(autouse=True)
def actions_fake(monkeypatch, tmp_path):
    calls = {"tap": [], "capture": [], "launch": []}

    def fake_tap(label):
        calls["tap"].append(label)
        return {"label": label, "x": 1, "y": 2}

    def fake_capture(var, label, attr="text"):
        calls["capture"].append(var)
        return {"var": var, "value": "42", "label": label, "tiebreak": ""}

    def fake_launch(package, stop_first=False, clear_data=False):
        calls["launch"].append((package, stop_first, clear_data))
        return {"status": "ok", "package": package}

    monkeypatch.setattr(engine, "_tap_label", fake_tap)
    monkeypatch.setattr(engine, "_capture", fake_capture)
    monkeypatch.setattr(engine, "_launch", fake_launch)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    return calls


def _flow(steps, **kw):
    return FlowDef(name=kw.pop("name", "f"), steps=steps, **kw)


def _run(flow, **kw):
    return engine.run_flow(flow, **kw)


def _tap(label):
    return {"tap": {"label": label}, "self_heal": False}


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# -- 1. one flows folder ---------------------------------------------------


def test_flows_dir_is_the_only_search_dir(tmp_path, monkeypatch):
    folder = tmp_path / "all_flows"
    folder.mkdir()
    cwd = tmp_path / "cwd"
    (cwd / "flows").mkdir(parents=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(config, "FLOWS_DIR", str(folder))
    assert library.flow_search_dirs() == [folder]


def test_unset_flows_dir_keeps_the_default_search(tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    (cwd / "flows").mkdir(parents=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(config, "FLOWS_DIR", "")
    assert cwd / "flows" in library.flow_search_dirs()


def test_name_lookup_finds_flows_in_subfolders(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FLOWS_DIR", str(tmp_path))
    _write(tmp_path / "settings" / "storage" / "open_storage.yaml",
           "name: open_storage\nsteps:\n  - log: {message: hi}\n")
    flow = library.load_flow("open_storage")
    assert flow.name == "open_storage"


def test_name_lookup_finds_a_nested_flow_by_folder_name(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FLOWS_DIR", str(tmp_path))
    _write(tmp_path / "login" / "flow.yaml", "name: login\nsteps:\n  - log: {message: hi}\n")
    assert library.load_flow("login").name == "login"


def test_duplicate_flow_names_are_an_error_listing_both_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "FLOWS_DIR", str(tmp_path))
    a = _write(tmp_path / "a" / "login.yaml", "name: login\nsteps:\n  - log: {message: x}\n")
    b = _write(tmp_path / "b" / "login.yaml", "name: login\nsteps:\n  - log: {message: y}\n")
    with pytest.raises(ValueError) as exc:
        library.load_flow("login")
    assert str(a) in str(exc.value) and str(b) in str(exc.value)


# -- 2. starts_on / ends_on: parsing ----------------------------------------


def test_starts_on_and_ends_on_parse_with_wait_until_syntax():
    flow = parse_flow(
        "name: f\nstarts_on: {element: Home}\nends_on: {element: Bills, timeout_s: 5}\n"
        "steps:\n  - log: {message: hi}\n")
    assert flow.starts_on == {"element": "Home"}
    assert flow.ends_on == {"element": "Bills", "timeout_s": 5}


@pytest.mark.parametrize("extra, text", [
    ("starts_on: {element: A, not_element: B}", "exactly one of"),
    ("starts_on: {element: A, timeout_s: 3}", "takes no timeout_s"),
    ("ends_on: {element: A, timeout_s: -1}", "timeout_s must be a positive number"),
    ("ends_on: Home", "must be a condition mapping"),
])
def test_bad_screen_conditions_are_validation_errors(extra, text):
    with pytest.raises(ValueError) as exc:
        parse_flow(f"name: f\n{extra}\nsteps:\n  - log: {{message: hi}}\n")
    assert text in str(exc.value)


# -- 2. starts_on / ends_on: runtime --------------------------------------


def test_starts_on_passes_when_the_screen_is_right(screen):
    r = _run(_flow([_tap("Go")], starts_on={"element": "Home"}))
    assert r.status == "passed"
    assert screen.dumps == 1  # the one dump the check needs


def test_starts_on_failure_names_the_screen_and_costs_no_wait(screen):
    screen.labels = ["Settings"]
    r = _run(_flow([_tap("Go")], starts_on={"element": "Home"}))
    d = r.to_dict()
    assert d["status"] == "failed" and d["ok"] is False
    assert d["failure"]["kind"] == "starts_on"
    assert d["failure"]["index"] == -1
    assert "flow started on the wrong screen" in d["failure"]["cause"]
    assert "element 'Home': not found" in d["failure"]["cause"]
    assert r.steps == []  # no step ran


def test_ends_on_waits_and_passes_when_the_end_screen_shows(screen, actions_fake):
    screen.labels = ["Home"]
    r = _run(_flow([_tap("Go")], ends_on={"element": "Home"}))
    assert r.status == "passed"
    assert actions_fake["tap"] == ["Go"]


def test_ends_on_failure_after_the_timeout(screen, monkeypatch):
    screen.labels = ["Settings"]
    r = _run(_flow([_tap("Go")], ends_on={"element": "Bills", "timeout_s": 0.01}))
    d = r.to_dict()
    assert d["status"] == "failed"
    assert d["failure"]["kind"] == "ends_on"
    assert d["failure"]["index"] == 1  # the step count
    assert d["failure"]["cause"].startswith("flow ended but its end screen is not showing")


def test_ends_on_polls_until_the_screen_appears(monkeypatch):
    s = Screen("Loading")
    monkeypatch.setattr(resolver, "get_view_xml", s)
    monkeypatch.setattr(time, "sleep", lambda secs: setattr(s, "labels", ["Bills"]))
    monkeypatch.setattr(engine, "_tap_label", lambda label: {"label": label, "x": 1, "y": 2})
    r = _run(_flow([_tap("Pay")], ends_on={"element": "Bills", "timeout_s": 5}))
    assert r.status == "passed"


def test_a_then_b_starts_on_costs_no_extra_dump(screen, monkeypatch, tmp_path):
    """A.ends_on dumps the screen once; B.starts_on reuses that tree."""
    lib = tmp_path / "lib"
    _write(lib / "a.yaml", "name: a\nends_on: {element: Home}\nsteps:\n  - tap: {label: Go}\n"
                           "    self_heal: false\n")
    _write(lib / "b.yaml", "name: b\nstarts_on: {element: Home}\nsteps:\n  - tap: {label: Next}\n"
                           "    self_heal: false\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    screen.labels = ["Home"]
    main = _flow([{"use": {"flow": "a"}}, {"use": {"flow": "b"}}])
    r = _run(main)
    assert r.status == "passed", r.to_dict()
    assert screen.dumps == 1


def test_a_tap_makes_the_tree_stale_so_starts_on_dumps_again(screen):
    screen.labels = ["Home"]
    flow = _flow([{"wait": {"seconds": 0}}, _tap("Go")], starts_on={"element": "Home"})
    # starts_on runs first (one dump); no tree reuse without a condition before it.
    _run(flow)
    ctx = FlowContext({})
    ctx.last_tree = "<stale/>"
    engine._run_step({"tap": {"label": "Go"}, "self_heal": False}, 0, ctx, None, 0)
    assert ctx.last_tree is None


def test_starts_on_called_from_use_names_the_calling_step(screen, monkeypatch, tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "login.yaml", "name: login\nstarts_on: {element: Sign in}\nsteps:\n  - log: {message: x}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    screen.labels = ["Home"]
    r = _run(_flow([{"use": {"flow": "login"}}]))
    assert r.status == "failed"
    assert r.failure["kind"] == "starts_on"
    assert "called from step 0 (use:login)" in r.failure["cause"]
    assert r.failure["step_path"] == [0, -1]


# -- 2b. recovery for starts_on / ends_on ----------------------------------


def test_starts_on_failure_returns_needs_recovery_and_retry_or_skip_resumes(screen):
    screen.labels = ["Settings"]
    flow = _flow([_tap("Go")], starts_on={"element": "Home"})
    first = _run(flow, recovery=True)
    assert first.status == "needs_recovery"
    rc = first.recovery_context
    assert rc["failed_step_index"] == -1 and rc["resume_scope"] == "step"
    assert rc["failed_path"] == "starts_on"

    # Retry after the app was fixed by hand: the check runs again and passes.
    # No recovery action was sent, so it is a plain pass, as for a step retry.
    screen.labels = ["Home"]
    retry = _run(flow, resume_from=-1, run_id=rc["run_id"], recovery=True)
    assert retry.status == "passed"

    # Skip: the check is not repeated and the steps run.
    screen.labels = ["Settings"]
    again = _run(flow, recovery=True)
    skip = _run(flow, resume_from=-1, run_id=again.recovery_context["run_id"], recovery=True,
                recovery_action={"action": "skip", "params": {}})
    assert skip.status == "passed_after_recovery"
    assert "starts_on" in skip.skipped_steps


def test_ends_on_failure_needs_recovery_and_skip_finishes_the_flow(screen):
    screen.labels = ["Settings"]
    flow = _flow([_tap("Go")], ends_on={"element": "Bills", "timeout_s": 0.01})
    first = _run(flow, recovery=True)
    assert first.status == "needs_recovery"
    assert first.recovery_context["failed_step_index"] == 1
    assert first.recovery_context["failed_path"] == "ends_on"
    skip = _run(flow, resume_from=1, run_id=first.recovery_context["run_id"], recovery=True,
                recovery_action={"action": "skip", "params": {}})
    assert skip.status == "passed_after_recovery"
    assert "ends_on" in skip.skipped_steps


# -- 3. outputs -----------------------------------------------------------


def _sub_with_outputs(lib, extra=""):
    _write(lib / "sub.yaml",
           "name: sub\noutputs: [total]\nsteps:\n"
           "  - capture: {var: total, from: {label: Total}}\n"
           "  - capture: {var: secret, from: {label: Secret}}\n" + extra)


def test_outputs_are_copied_to_the_caller_and_shown_as_captures(monkeypatch, tmp_path, screen):
    lib = tmp_path / "lib"
    _sub_with_outputs(lib)
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    r = _run(_flow([{"use": {"flow": "sub"}}]))
    assert r.status == "passed"
    assert r.final_vars["total"] == "42"
    assert "secret" not in r.final_vars  # unlisted vars do not leak
    assert r.steps[0].captures == {"total": "42"}


def test_an_unset_output_is_an_empty_string(monkeypatch, tmp_path, screen):
    lib = tmp_path / "lib"
    _write(lib / "sub.yaml", "name: sub\noutputs: [ghost]\nsteps:\n  - log: {message: x}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    r = _run(_flow([{"use": {"flow": "sub"}}]))
    assert r.status == "passed"
    assert r.final_vars["ghost"] == ""


def test_an_output_never_set_is_a_validation_warning(tmp_path):
    p = _write(tmp_path / "f.yaml", "name: f\noutputs: [ghost, total]\nsteps:\n"
                                    "  - capture: {var: total, from: {label: Total}}\n")
    res = library.validate_flow_file(str(p))
    assert res["ok"] is True
    assert any("output 'ghost'" in w for w in res["warnings"])
    assert not any("output 'total'" in w for w in res["warnings"])


def test_bad_outputs_is_a_validation_error(tmp_path):
    with pytest.raises(ValueError):
        parse_flow("name: f\noutputs: not-a-list\nsteps: []\n")


# -- 4. launch step --------------------------------------------------------


def test_launch_step_passes_its_flags_to_the_shared_launcher(actions_fake):
    r = _run(_flow([{"launch": {"package": "com.example.app", "stop_first": True,
                                "clear_data": False}}]))
    assert r.status == "passed"
    assert actions_fake["launch"] == [("com.example.app", True, False)]


def test_launch_step_needs_a_package(tmp_path):
    with pytest.raises(ValueError) as exc:
        parse_flow("name: f\nsteps:\n  - launch: {stop_first: true}\n")
    assert "launch needs 'package'" in str(exc.value)


def test_a_launch_that_does_not_come_up_fails_the_step(monkeypatch):
    monkeypatch.setattr(engine, "_launch", lambda *a, **k: (_ for _ in ()).throw(
        engine.StepFailed("launch: 'com.example.app' did not come up (launch_failed)")))
    r = _run(_flow([{"launch": {"package": "com.example.app"}}]))
    assert r.status == "failed"
    assert "did not come up" in r.error


def test_launch_clears_the_tree_so_starts_on_dumps(screen, actions_fake):
    screen.labels = ["Home"]
    ctx = FlowContext({})
    ctx.last_tree = "<stale/>"
    engine._run_step({"launch": {"package": "com.example.app"}}, 0, ctx, None, 0)
    assert ctx.last_tree is None


def test_launch_shares_the_app_tool_code(monkeypatch):
    seen = {}

    class Dev:
        def shell(self, cmd, timeout=None):
            seen.setdefault("cmds", []).append(cmd)
            if cmd.startswith("cmd package resolve-activity"):
                return "priority=0\ncom.example.app/.MainActivity"
            return ""

    monkeypatch.setattr(device, "get_device", lambda: Dev())
    monkeypatch.setattr(device, "ensure_screen_awake", lambda: None)
    monkeypatch.setattr(device, "quick_activity", lambda: "com.example.app/.MainActivity")
    d = tools.launch_package("com.example.app", stop_first=True)
    assert d["status"] == "ok" and d["component"] == "com.example.app/.MainActivity"
    assert "am force-stop com.example.app" in seen["cmds"]


# -- 4b. base-activity false negative (launch_and_supervise and app tool) ---

# Settings is the top task (#7). Its screen on top is the search activity of the
# intelligence package; a second, background task belongs to that package.
_DUMP = """\
ACTIVITY MANAGER ACTIVITIES
  Display #0
    * RootTask #3
      * Task{3c4d #12 type=standard A=10102:com.google.android.settings.intelligence U=0}
        realActivity=com.google.android.settings.intelligence/.SearchActivity
      * Task{1a2b #7 type=standard A=10101:com.android.settings U=0 visible=true}
        mBaseIntent=Intent {cmp=com.android.settings/.Settings}
        baseActivity=ComponentInfo{com.android.settings/com.android.settings.Settings}
        realActivity=com.android.settings/.Settings
    mResumedActivity: ActivityRecord{9f u0 com.google.android.settings.intelligence/.SearchActivity t7}
"""


def test_top_task_packages_reads_the_resumed_tasks_base_activity():
    pkgs = device.top_task_packages(_DUMP)
    assert pkgs == {"com.android.settings"}  # the background task (#12) is not the top one


def test_top_task_packages_empty_without_a_resumed_task():
    assert device.top_task_packages("nothing here") == set()


class _FakeDevice:
    def __init__(self, dump):
        self.dump = dump
        self.dumpsys_calls = 0

    def shell(self, cmd, timeout=None):
        if cmd.startswith("dumpsys activity activities"):
            self.dumpsys_calls += 1
            return self.dump
        if cmd.startswith("cmd package resolve-activity"):
            return "priority=0\ncom.android.settings/.Settings"
        return ""


def test_app_launch_is_ok_when_the_top_task_belongs_to_the_package(monkeypatch):
    fake = _FakeDevice(_DUMP)
    monkeypatch.setattr(device, "get_device", lambda: fake)
    monkeypatch.setattr(device, "ensure_screen_awake", lambda: None)
    monkeypatch.setattr(device, "quick_activity",
                        lambda: "com.google.android.settings.intelligence/.SearchActivity")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    out = json.loads(tools.handle_app({"action": "launch", "package_name": "com.android.settings"})[0].text)
    assert out["status"] == "ok"
    assert "base activity" in out["note"]
    assert fake.dumpsys_calls >= 1


def test_app_launch_does_not_dump_when_the_foreground_matches(monkeypatch):
    fake = _FakeDevice(_DUMP)
    monkeypatch.setattr(device, "get_device", lambda: fake)
    monkeypatch.setattr(device, "ensure_screen_awake", lambda: None)
    monkeypatch.setattr(device, "quick_activity", lambda: "com.android.settings/.Settings")
    monkeypatch.setattr(time, "sleep", lambda s: None)
    out = json.loads(tools.handle_app({"action": "launch", "package_name": "com.android.settings"})[0].text)
    assert out["status"] == "ok" and "note" not in out
    assert fake.dumpsys_calls == 0


# -- 5. size warning ---------------------------------------------------------


def _many(n):
    return [{"log": {"message": str(i)}} for i in range(n)]


def test_a_flow_over_24_steps_gets_a_warning_not_an_error(tmp_path):
    p = _write(tmp_path / "big.yaml",
               "name: big\nsteps:\n" + "".join(f"  - log: {{message: '{i}'}}\n" for i in range(25)))
    res = library.validate_flow_file(str(p))
    assert res["ok"] is True
    msg = [w for w in res["warnings"] if "steps" in w][0]
    assert msg.startswith("big has 25 steps (limit 24)")
    assert "Pieces and suites" in msg
    assert "max_steps: 25" in msg and "ANDROID_AUTOMATION_FLOW_MAX_STEPS" in msg


def test_max_steps_in_the_flow_raises_the_limit(tmp_path):
    p = _write(tmp_path / "big.yaml",
               "name: big\nmax_steps: 30\nsteps:\n" + "".join(
                   f"  - log: {{message: '{i}'}}\n" for i in range(25)))
    assert "warnings" not in library.validate_flow_file(str(p))


def test_the_env_limit_applies_without_max_steps(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "FLOW_MAX_STEPS", 3)
    p = _write(tmp_path / "f.yaml", "name: f\nsteps:\n" + "".join(
        f"  - log: {{message: '{i}'}}\n" for i in range(4)))
    assert any("limit 3" in w for w in library.validate_flow_file(str(p))["warnings"])


def test_nested_steps_count_and_use_targets_do_not(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    _write(lib / "child.yaml", "name: child\nsteps:\n" + "".join(
        f"  - log: {{message: '{i}'}}\n" for i in range(30)))
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    main = _flow([{"if": {"element": "Home", "then": [_tap("A"), _tap("B")]}},
                  {"use": {"flow": "child"}}])
    assert library.count_steps(main.steps) == 4  # if + 2 taps + use; child not expanded


def test_a_run_gets_the_size_warning_in_its_result(monkeypatch, screen):
    monkeypatch.setattr(config, "FLOW_MAX_STEPS", 2)
    r = _run(_flow([_tap("A"), _tap("B"), _tap("C")], name="three"))
    assert r.status == "passed"
    assert r.to_dict()["warnings"] == ["three has 3 steps (limit 2): consider splitting it into "
                                       "pieces linked with use: (see FLOWS.md 'Pieces and "
                                       "suites'). To allow it, set max_steps: 3 in the flow, "
                                       "or raise ANDROID_AUTOMATION_FLOW_MAX_STEPS."]


# -- 6. missing starts_on / ends_on warning -----------------------------------


def test_using_a_flow_without_starts_or_ends_warns(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    _write(lib / "bare.yaml", "name: bare\nsteps:\n  - log: {message: x}\n")
    _write(lib / "bound.yaml", "name: bound\nstarts_on: {element: A}\nends_on: {element: B}\n"
                               "steps:\n  - log: {message: x}\n")
    main = _write(lib / "main.yaml",
                  "name: main\nsteps:\n  - use: {flow: bare.yaml}\n  - use: {flow: bound.yaml}\n")
    res = library.validate_flow_file(str(main))
    assert res["ok"] is True
    text = " ".join(res["warnings"])
    assert "used flow 'bare' has no starts_on" in text
    assert "used flow 'bare' has no ends_on" in text
    assert "bound" not in text


def test_a_flow_without_uses_gets_no_wiring_warning(tmp_path):
    p = _write(tmp_path / "solo.yaml", "name: solo\nsteps:\n  - log: {message: x}\n")
    assert "warnings" not in library.validate_flow_file(str(p))


# -- 7. list_flows index -----------------------------------------------------


def test_list_flows_is_a_compact_index(monkeypatch, tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "nav" / "open_settings.yaml",
           "name: open_settings\ndescription: Open the settings app.\noutputs: [screen]\n"
           "starts_on: {element: Home}\nends_on: {element: Settings, timeout_s: 5}\n"
           "steps:\n  - capture: {var: screen, from: {label: Settings}}\n")
    _write(lib / "suite.yaml",
           "name: settings_suite\ndescription: |\n  Two lines\n  here.\n"
           "steps:\n  - use: {flow: open_settings}\n  - use: {flow: open_settings}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    out = json.loads(tools.handle_list_flows({})[0].text)
    by = {f["name"]: f for f in out["flows"]}
    nav = by["open_settings"]
    assert nav["path"] == "nav/open_settings.yaml"
    assert nav["description"] == "Open the settings app."
    assert nav["outputs"] == ["screen"]
    assert nav["starts_on"] == "element=Home"
    assert nav["ends_on"] == "element=Settings timeout_s=5"
    assert nav["steps"] == 1
    assert "suite" not in nav and "uses" not in nav
    suite = by["settings_suite"]
    assert suite["suite"] is True
    assert suite["uses"] == ["open_settings"]
    assert suite["description"] == "Two lines"
    assert "inputs" not in suite and "outputs" not in suite  # only keys with values


def test_list_flows_reports_duplicate_names(monkeypatch, tmp_path):
    lib = tmp_path / "lib"
    _write(lib / "a" / "x.yaml", "name: x\nsteps:\n  - log: {message: 1}\n")
    _write(lib / "b" / "x.yaml", "name: x\nsteps:\n  - log: {message: 2}\n")
    monkeypatch.setattr(config, "FLOWS_DIR", str(lib))
    out = json.loads(tools.handle_list_flows({})[0].text)
    assert out["total"] == 1
    assert out["duplicates"][0]["name"] == "x" and len(out["duplicates"][0]["paths"]) == 2


# -- 8. new_flow template ------------------------------------------------------


def test_new_flow_template_has_the_piece_keys_and_validates(tmp_path):
    out = library.new_flow("demo_piece", "A demo.", out_dir=str(tmp_path))
    text = open(out["path"], encoding="utf-8").read()
    for key in ("starts_on:", "ends_on:", "outputs:"):
        assert key in text
    assert library.validate_flow_file(out["path"])["ok"] is True


# -- 9. the result contract is unchanged for flows without the new keys --------


def test_a_plain_flow_result_has_no_new_keys(screen):
    r = _run(_flow([_tap("Home")], name="plain"))
    d = r.to_dict()
    assert set(d) == {"name", "status", "ok", "error", "elapsed_s", "artifacts_dir",
                      "source_path", "step_count", "passed_steps", "failed_steps",
                      "optional_failures", "steps", "final_vars", "recovery_context",
                      "resume_from", "recovered"}
    assert "last_tree" not in d


def test_the_launch_action_fails_a_step_when_there_is_no_launcher(monkeypatch):
    from android_automation.flows import actions
    monkeypatch.setattr(tools, "launch_package", lambda *a, **k: {"status": "no_launcher"})
    with pytest.raises(actions.StepFailed) as exc:
        actions._launch("com.example.lib")
    assert "has no launcher activity" in str(exc.value)
