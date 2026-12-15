"""Tests for the flow test_patch ops (AI-in-the-loop flow editing)."""

import pytest

from android_automation.flows.patch import (
    apply_test_patch,
    REPLACE_STEP,
    UPDATE_STEP,
    INSERT_STEP,
    REMOVE_STEP,
    SKIP_STEP,
)


def _steps():
    return [
        {"tap": {"label": "Start"}},
        {"tap": {"label": "Join Restaurant"}},
        {"set_text": {"label": "Code", "value": "123"}},
    ]


def test_replace_step():
    steps = _steps()
    res = apply_test_patch(steps, [
        {"op": REPLACE_STEP, "step_index": 1, "step": {"tap": {"label": "Sign In"}}},
    ])
    assert res.changed and not res.errors
    assert steps[1] == {"tap": {"label": "Sign In"}}


def test_update_step():
    steps = _steps()
    res = apply_test_patch(steps, [
        {"op": UPDATE_STEP, "step_index": 2, "fields": {"value": "456"}},
    ])
    assert res.changed and not res.errors
    assert steps[2]["value"] == "456"
    assert steps[2]["set_text"] == {"label": "Code", "value": "123"}  # untouched


def test_insert_step_before():
    steps = _steps()
    res = apply_test_patch(steps, [
        {"op": INSERT_STEP, "step_index": 1, "before": True,
         "step": {"wait": 0.5}},
    ])
    assert res.changed and not res.errors
    assert steps[1] == {"wait": 0.5}
    assert len(steps) == 4


def test_remove_step():
    steps = _steps()
    res = apply_test_patch(steps, [{"op": REMOVE_STEP, "step_index": 0}])
    assert res.changed and not res.errors
    assert len(steps) == 2
    assert steps[0] == {"tap": {"label": "Join Restaurant"}}


def test_skip_step_marks_optional():
    steps = _steps()
    res = apply_test_patch(steps, [{"op": SKIP_STEP, "step_index": 1}])
    assert res.changed and not res.errors
    assert steps[1].get("optional") is True


def test_out_of_range_records_error():
    steps = _steps()
    res = apply_test_patch(steps, [{"op": REMOVE_STEP, "step_index": 99}])
    assert not res.changed
    assert res.errors


@pytest.mark.parametrize("op", ["nonsense", "replace_action", "set_assertion"])
def test_unknown_or_removed_op_names_supported_ops(op):
    steps = _steps()
    res = apply_test_patch(steps, [{"op": op, "step_index": 0}])
    assert not res.changed
    assert len(res.errors) == 1
    err = res.errors[0]
    assert f"unknown op '{op}'" in err
    for supported in ("replace_step", "update_step", "insert_step", "remove_step", "skip_step"):
        assert supported in err
    assert steps == _steps()
