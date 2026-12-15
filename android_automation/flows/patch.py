"""Test-patch ops — apply the AI's edits to a failed flow's steps in memory.

The AI-in-the-loop contract (return-control model):

1. ``run_flow`` fails a step and all fallbacks are exhausted.
2. The runner returns ``status=needs_recovery`` with a ``recovery_context``
   (screen description, UI tree, failed step index, prior attempts).
3. The session AI inspects that context and calls back with an optional
   ``recovery_action`` (a one-off device fix) and an optional ``test_patch``
   (edits to the flow steps).
4. The engine applies the patch in memory and resumes from the failed step.

Patch ops operate on the *ordered step list*. Indices refer to the top-level
steps of a flow (``FlowDef.steps``), as the
runner/engine use them for ``resume_from``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import copy

# Step-level ops — apply to the ordered list of steps.
REPLACE_STEP = "replace_step"        # replace an entire step dict
UPDATE_STEP = "update_step"          # merge/overwrite keys inside a step dict
INSERT_STEP = "insert_step"          # insert a new step before/after index
REMOVE_STEP = "remove_step"          # delete a step
SKIP_STEP = "skip_step"              # mark a step optional (recorded, not fatal)

_VALID_OPS = {
    REPLACE_STEP, UPDATE_STEP, INSERT_STEP, REMOVE_STEP, SKIP_STEP,
}


@dataclass
class PatchResult:
    """Outcome of applying a list of patch ops."""
    applied: list[str] = field(default_factory=list)   # op descriptions that succeeded
    errors: list[str] = field(default_factory=list)    # op failures (op is skipped)
    changed: bool = False

    def to_dict(self) -> dict:
        return {
            "applied": self.applied,
            "errors": self.errors,
            "changed": self.changed,
        }


def _as_int(value, *, name: str, errors: list[str]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"'{name}' must be an integer")
        return None
    return value


def _step_index(op: dict, errors: list[str]) -> int | None:
    return _as_int(op.get("step_index"), name="step_index", errors=errors)


def apply_test_patch(steps: list, ops: list) -> PatchResult:
    """Apply a list of patch ops to a mutable list of step dicts.

    ``steps`` is a list of flow step mappings (a single action key such as
    ``tap`` plus common keys); each is treated as an atomic dict.

    Returns a PatchResult; mutates ``steps`` in place. Does NOT write to disk —
    the caller decides whether to persist.
    """
    result = PatchResult()
    working = copy.deepcopy(steps)
    steps[:] = working

    for i, op in enumerate(ops or []):
        if not isinstance(op, dict):
            result.errors.append(f"op[{i}] is not a mapping")
            continue
        op_type = op.get("op", "")
        if op_type not in _VALID_OPS:
            result.errors.append(f"op[{i}]: unknown op '{op_type}' (supported: {', '.join(sorted(_VALID_OPS))})")
            continue

        errors: list[str] = []
        desc = _execute_op(steps, op, op_type, errors)
        if errors:
            result.errors.append(f"op[{i}] {op_type}: " + "; ".join(errors))
        else:
            result.applied.append(desc)
            result.changed = True

    return result


def _execute_op(steps: list, op: dict, op_type: str, errors: list[str]) -> str:
    if op_type == REPLACE_STEP:
        idx = _step_index(op, errors)
        new_step = op.get("step")
        if idx is None or not isinstance(new_step, dict):
            if idx is None:
                return ""
            errors.append("'step' must be a mapping")
            return ""
        if not (0 <= idx < len(steps)):
            errors.append(f"step_index {idx} out of range (0..{len(steps) - 1})")
            return ""
        steps[idx] = copy.deepcopy(new_step)
        return f"replace_step[{idx}]"

    if op_type == UPDATE_STEP:
        idx = _step_index(op, errors)
        fields = op.get("fields")
        if idx is None or not isinstance(fields, dict):
            if idx is None:
                return ""
            errors.append("'fields' must be a mapping")
            return ""
        if not (0 <= idx < len(steps)):
            errors.append(f"step_index {idx} out of range (0..{len(steps) - 1})")
            return ""
        steps[idx] = {**steps[idx], **copy.deepcopy(fields)}
        return f"update_step[{idx}]"

    if op_type == INSERT_STEP:
        idx = _step_index(op, errors)
        new_step = op.get("step")
        before = bool(op.get("before", False))
        if idx is None or not isinstance(new_step, dict):
            if idx is None:
                return ""
            errors.append("'step' must be a mapping")
            return ""
        if not (0 <= idx <= len(steps)):
            errors.append(f"step_index {idx} out of range (0..{len(steps)})")
            return ""
        insert_at = idx if before else idx + 1
        steps.insert(insert_at, copy.deepcopy(new_step))
        return f"insert_step@{insert_at}"

    if op_type == REMOVE_STEP:
        idx = _step_index(op, errors)
        if idx is None:
            return ""
        if not (0 <= idx < len(steps)):
            errors.append(f"step_index {idx} out of range (0..{len(steps) - 1})")
            return ""
        del steps[idx]
        return f"remove_step[{idx}]"

    if op_type == SKIP_STEP:
        idx = _step_index(op, errors)
        if idx is None:
            return ""
        if not (0 <= idx < len(steps)):
            errors.append(f"step_index {idx} out of range (0..{len(steps) - 1})")
            return ""
        # Mark optional so a failure there no longer aborts the run.
        steps[idx]["optional"] = True
        return f"skip_step[{idx}]"

    return ""
