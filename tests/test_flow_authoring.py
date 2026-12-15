"""Flow authoring contract checks (#37).

Mistakes in a flow fail loudly: misplaced step-level keys, unresolved ${var},
unmet `inputs:` declarations. Rendering is lazy (per step, per iteration) and
`wait_until` var conditions see the flow's vars. The device is mocked at the
action layer, so the real engine, parser and context run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from android_automation.flows import engine, actions, assertions
from android_automation.flows.actions import StepFailed
from android_automation.flows.context import FlowContext
from android_automation.flows.errors import UnresolvedVar
from android_automation.flows.inputs import bind_inputs, parse_input_specs
from android_automation.flows.models import FlowDef
from android_automation.flows.parser import parse_flow, validate_flow


@pytest.fixture(autouse=True)
def device(monkeypatch, tmp_path):
    """Records typed text and taps; captures return the label upper-cased."""
    log = {"typed": [], "taps": [], "heal": []}

    def fake_set_text(label, value, hide_keyboard=True):
        log["typed"].append((label, value))
        return {"label": label, "value": value, "hide_method": "none"}

    def fake_tap(label):
        log["taps"].append(label)
        if "Nope" in label:
            raise StepFailed(f"element '{label}' not found")
        return {"label": label, "x": 1, "y": 2}

    def fake_capture(var, label, attr="text"):
        return {"var": var, "value": f"v-{label}", "label": label}

    def fake_derived(action, cfg):
        log["heal"].append((action, cfg))
        return []

    monkeypatch.setattr(engine, "_set_text", fake_set_text)
    monkeypatch.setattr(engine, "_tap_label", fake_tap)
    monkeypatch.setattr(engine, "_capture", fake_capture)
    monkeypatch.setattr(engine, "_derived_fallbacks", fake_derived)
    monkeypatch.setattr(engine, "DEFAULT_ARTIFACTS", tmp_path)
    return log


def _run(steps, inputs=None, flow_inputs=None, vars=None, on_error=None):
    flow = FlowDef(name="f", steps=steps, inputs=flow_inputs or {},
                   vars=vars or {}, on_error=on_error or [])
    return engine.run_flow(flow, inputs=inputs)


def _set(value, label="Field"):
    return {"set_text": {"label": label, "value": value}}


# -- step-level keys inside the action config -------------------------------


@pytest.mark.parametrize("key,val", [
    ("self_heal", False), ("optional", True), ("fallbacks", []),
    ("name", "x"), ("goal", "g"), ("hint", "h")])
def test_step_level_key_inside_action_config_is_rejected(key, val):
    flow = FlowDef(name="f", steps=[
        {"tap": {"label": "Home"}},
        {"tap": {"label": "X", key: val}, "name": "pay"}])
    errs = validate_flow(flow)
    assert len(errs) == 1
    assert "step[1]" in errs[0] and f"'{key}'" in errs[0]
    assert "beside 'tap:'" in errs[0]


def test_misplaced_key_in_nested_block_names_the_nested_step():
    flow = FlowDef(name="f", steps=[
        {"if": {"element": "A", "then": [{"tap": {"label": "B", "self_heal": False}}]}}])
    errs = validate_flow(flow)
    assert any("step[0].then[0]" in e and "self_heal" in e for e in errs)


def test_misplaced_key_parse_raises_and_run_reports_invalid_flow(device):
    with pytest.raises(ValueError, match="self_heal"):
        parse_flow("name: f\nsteps:\n  - tap: {label: X, self_heal: false}\n")
    r = _run([{"tap": {"label": "Nope", "self_heal": False}}])
    assert r.status == "invalid_flow" and not r.ok
    assert "self_heal" in r.error and r.to_dict()["errors"]
    assert device["taps"] == []  # no step ran


def test_step_level_keys_beside_the_action_still_work(device):
    r = _run([{"tap": {"label": "Nope"}, "optional": True, "self_heal": False}])
    assert r.status == "passed_with_failures"


def test_validate_flow_file_reports_misplaced_key(tmp_path):
    from android_automation.flows import validate_flow_file
    p = tmp_path / "bad.yaml"
    p.write_text("name: bad\nsteps:\n  - tap: {label: X, optional: true}\n")
    res = validate_flow_file(str(p))
    assert res["ok"] is False
    assert "optional" in (res.get("error", "") + " ".join(res.get("errors", [])))


# -- unresolved ${var} ------------------------------------------------------


def test_unresolved_var_fails_step_naming_variable_and_never_types(device):
    r = _run([_set("a=${nope}")])
    assert r.status == "failed"
    assert device["typed"] == []
    assert "${nope}" in r.failure["cause"]
    assert "set_text.value" in r.failure["cause"]
    assert r.failure["index"] == 0 and r.failure["action"] == "set_text"
    assert r.failure["kind"] == "unresolved_var"


def test_unresolved_var_is_not_self_healed_or_retried(device):
    r = _run([{"tap": {"label": "${nope}"}}])
    assert r.status == "failed"
    assert device["heal"] == [] and device["taps"] == []
    assert r.steps[0].fallbacks_tried == []


def test_unresolved_var_inside_retry_does_not_retry(device):
    r = _run([{"retry": {"times": 5, "do": [{"log": {"message": "${nope}"}}]}}])
    assert r.status == "failed"
    assert len(r.steps[0].children) == 1
    assert r.failure["kind"] == "unresolved_var"
    assert "tap" not in r.failure["path"] and "${nope}" in r.failure["cause"]


def test_unresolved_var_in_if_condition_and_repeat_times():
    assert _run([{"if": {"equals": {"value": "${nope}", "match": "x"}, "then": []}}]).status == "failed"
    r = _run([{"repeat": {"times": "${n}", "do": []}}])
    assert r.status == "failed" and "${n}" in r.error


def test_unresolved_var_in_optional_step_is_optional_failure():
    assert _run([{**_set("${nope}"), "optional": True}]).status == "passed_with_failures"


def test_defined_var_and_empty_value_resolve(device):
    r = _run([_set("[${a}]")], vars={"a": ""})
    assert r.status == "passed" and device["typed"] == [("Field", "[]")]


def test_escape_renders_literal_dollar_brace(device):
    r = _run([_set("cost $${x} and ${a}")], vars={"a": "1"})
    assert r.status == "passed"
    assert device["typed"] == [("Field", "cost ${x} and 1")]


def test_value_containing_template_is_not_rerendered(device):
    r = _run([_set("${a}")], vars={"a": "${b}"})
    assert r.status == "passed" and device["typed"] == [("Field", "${b}")]


def test_flow_error_vars_available_in_on_error(device):
    r = _run([{"tap": {"label": "Nope"}, "self_heal": False}],
             on_error=[{"log": {"message": "failed ${flow_error}: ${flow_error_cause}"}}])
    assert r.status == "failed" and r.to_dict()["on_error"]["ok"] is True


def test_context_render_error_names_where():
    with pytest.raises(UnresolvedVar) as e:
        FlowContext({"a": "1"}).render_dict({"x": ["ok ${a}", "bad ${zz}"]}, "tap")
    assert "${zz}" in str(e.value) and "tap.x[1]" in str(e.value)


# -- inputs -----------------------------------------------------------------


def test_missing_required_input_is_invalid_flow_before_any_step(device):
    r = _run([_set("req=[${req}]")], flow_inputs={"req": "string", "other": "number"})
    assert r.status == "invalid_flow" and not r.ok
    assert "req" in r.error and "other" in r.error
    assert device["typed"] == []


def test_short_form_input_given_is_bound(device):
    r = _run([_set("${req}")], inputs={"req": "hello"}, flow_inputs={"req": "string"})
    assert r.status == "passed" and device["typed"] == [("Field", "hello")]


def test_input_default_makes_it_optional_and_given_overrides(device):
    decl = {"table": {"type": "number", "default": 4}}
    assert _run([_set("${table}")], flow_inputs=decl).status == "passed"
    assert device["typed"][-1] == ("Field", "4")
    _run([_set("${table}")], inputs={"table": 9}, flow_inputs=decl)
    assert device["typed"][-1] == ("Field", "9")


def test_required_false_without_default_is_rejected_naming_input(device):
    from android_automation.flows.inputs import parse_input_specs
    decl = {"note": {"type": "string", "required": False}}
    _, errs = parse_input_specs(decl)
    assert len(errs) == 1 and "'note'" in errs[0] and "default" in errs[0]
    r = _run([{"log": {"message": "hi"}}], flow_inputs=decl)
    assert r.status != "passed"
    ok = {"note": {"type": "string", "required": False, "default": ""}}
    assert parse_input_specs(ok)[1] == []
    assert _run([_set("${note}")], inputs={"note": "n"}, flow_inputs=ok).status == "passed"


def test_declared_input_satisfied_by_vars_default(device):
    r = _run([_set("${code}")], flow_inputs={"code": "string"}, vars={"code": "dflt"})
    assert r.status == "passed" and device["typed"] == [("Field", "dflt")]


def test_input_type_validation():
    v, errs = bind_inputs({"n": "number", "b": "bool", "s": "string"},
                          {"n": "abc", "b": "maybe", "s": ["x"]})
    assert len(errs) == 3 and {"n", "b", "s"} == {e.split("'")[1] for e in errs}
    v, errs = bind_inputs({"n": "number", "b": "bool"}, {"n": "3.5", "b": True})
    assert errs == [] and v == {"n": "3.5", "b": "true"}
    assert bind_inputs({"b": "bool"}, {"b": 1})[1]  # 1 is not a bool
    assert bind_inputs({"n": "number"}, {"n": True})[1]  # bool is not a number


def test_wrong_input_type_at_run_is_invalid_flow(device):
    r = _run([_set("${n}")], inputs={"n": "abc"}, flow_inputs={"n": "number"})
    assert r.status == "invalid_flow" and "'n'" in r.error and device["typed"] == []


def test_input_declaration_validation():
    _, errs = parse_input_specs({"a": "widget", "b": {"type": "number", "default": "x"},
                                 "c": {"bogus": 1}, "d": 5,
                                 "e": {"required": "yes"}})
    text = " | ".join(errs)
    for needle in ("'a'", "'b'", "'c'", "'d'", "'e'"):
        assert needle in text
    flow = FlowDef(name="f", inputs={"a": "widget"}, steps=[{"log": {"message": "x"}}])
    assert any("input 'a'" in e for e in validate_flow(flow))


def test_undeclared_inputs_pass_through(device):
    r = _run([_set("${extra}")], inputs={"extra": "e"})
    assert r.status == "passed" and device["typed"] == [("Field", "e")]


def test_use_passes_typed_with_values(tmp_path, monkeypatch, device):
    sub = FlowDef(name="sub", inputs={"n": "number", "flag": "bool"},
                  steps=[_set("${n}-${flag}")])
    from android_automation.flows import library
    monkeypatch.setattr(library, "load_flow", lambda t: sub)
    r = _run([{"use": {"flow": "sub", "with": {"n": "${a}", "flag": True}}}], vars={"a": "7"})
    assert r.status == "passed" and device["typed"] == [("Field", "7-true")]
    r = _run([{"use": {"flow": "sub", "with": {"n": "x"}}}])
    assert r.status == "invalid_flow" or r.status == "failed"
    assert not r.ok


# -- lazy rendering ---------------------------------------------------------


def test_capture_in_if_block_visible_to_later_step_in_same_block(device):
    r = _run([{"if": {"equals": {"value": "a", "match": "a"}, "then": [
        {"capture": {"var": "t", "from": {"label": "Total"}}},
        _set("got ${t}")]}}])
    assert r.status == "passed"
    assert device["typed"] == [("Field", "got v-Total")]


def test_capture_in_repeat_visible_and_rerendered_each_iteration(device, monkeypatch):
    n = {"i": 0}

    def cap(var, label, attr="text"):
        n["i"] += 1
        return {"var": var, "value": f"c{n['i']}", "label": label}

    monkeypatch.setattr(engine, "_capture", cap)
    r = _run([{"repeat": {"times": 3, "do": [
        {"capture": {"var": "t", "from": {"label": "L"}}}, _set("${t}")]}}])
    assert r.status == "passed"
    assert [v for _, v in device["typed"]] == ["c1", "c2", "c3"]


def test_capture_in_retry_block_visible(device):
    r = _run([{"retry": {"times": 1, "do": [
        {"capture": {"var": "t", "from": {"label": "L"}}}, _set("${t}")]}}])
    assert r.status == "passed" and device["typed"] == [("Field", "v-L")]


def test_repeat_while_condition_rerendered_each_iteration(device, monkeypatch):
    seen = []

    def fake_eval(cond, ctx):
        seen.append(dict(cond))
        return len(seen) <= 2, "d"

    monkeypatch.setattr(assertions, "evaluate_condition", fake_eval)
    r = _run([{"repeat": {"while": {"element": "Row ${i}"}, "do": [
        {"capture": {"var": "i", "from": {"label": "x"}}}]}}], vars={"i": "0"})
    assert r.status == "passed"
    assert [c["element"] for c in seen] == ["Row 0", "Row v-x", "Row v-x"]


def test_nested_steps_not_rendered_before_block_runs(device):
    # `${t}` is not defined until the capture inside the block runs.
    r = _run([{"if": {"equals": {"value": "a", "match": "a"}, "then": [
        {"capture": {"var": "t", "from": {"label": "L"}}}, _set("${t}")]}}])
    assert r.status == "passed"


# -- wait_until var condition -------------------------------------------------


def test_wait_until_var_condition_sees_flow_vars(monkeypatch):
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    r = _run([{"wait_until": {"var": {"name": "ready", "equals": "yes"}, "timeout_s": 1}}],
             vars={"ready": "yes"})
    assert r.status == "passed"


def test_wait_until_var_condition_false_times_out(monkeypatch):
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    r = _run([{"wait_until": {"var": {"name": "ready", "equals": "yes"}, "timeout_s": 0.01}}],
             vars={"ready": "no"})
    assert r.status == "failed" and "timed out" in r.error


def test_wait_until_var_after_capture_in_same_flow(monkeypatch):
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    r = _run([{"capture": {"var": "t", "from": {"label": "L"}}},
              {"wait_until": {"var": {"name": "t", "equals": "v-L"}, "timeout_s": 1}}])
    assert r.status == "passed"


def test_wait_until_renders_templates_in_condition(monkeypatch):
    monkeypatch.setattr(actions.time, "sleep", lambda s: None)
    r = _run([{"wait_until": {"var": {"name": "a", "equals": "${b}"}, "timeout_s": 1}}],
             vars={"a": "z", "b": "z"})
    assert r.status == "passed"


def test_assert_equals_escape_survives_single_render():
    r = _run([{"assert": {"equals": {"value": "${a}", "match": "regex:^\\$\\{x\\}$"}}}],
             vars={"a": "${x}"})
    assert r.status == "passed"


# -- example flows ------------------------------------------------------------


def test_example_flows_validate_and_bind_inputs():
    from android_automation.flows import library
    for f in sorted((Path(__file__).parent.parent / "flows").glob("*.yaml")):
        flow = library.load_flow(str(f))
        assert validate_flow(flow) == []
        values, errs = bind_inputs(flow.inputs, {k: "x" for k in flow.inputs}, flow.vars)
        assert errs == []


def test_new_flow_template_validates(tmp_path):
    from android_automation.flows import library
    out = library.new_flow("tmpl", "goal", out_dir=str(tmp_path))
    flow = library.load_flow(out["path"])
    assert validate_flow(flow) == []
    assert "$${" in Path(out["path"]).read_text() or "inputs" in Path(out["path"]).read_text()
