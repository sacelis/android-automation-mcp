from __future__ import annotations

import contextvars
import json
import threading
import time
from pathlib import Path
from typing import Callable

from .. import config
from ..device_errors import DeviceUnreachable, is_device_unreachable
from .models import FlowDef, FlowResult, StepOutcome, is_suite
from .context import FlowContext
from .errors import UnresolvedVar
from .inputs import bind_inputs
from .parser import validate_flow
from ..resolver import InvalidIndex, normalize_index
from .actions import (
    StepFailed, _tap_label, _tap_any, _set_text, _scroll_to,
    _wait_until, _capture, _assert, _screenshot, _press_key, _launch,
    _tap_xy, _long_press, _swipe, _pinch, _scroll, _scroll_to_end,
    _open_link, _assert_log, _device_time, mask_uri,
)

DEFAULT_ARTIFACTS = Path.home() / ".android-automation" / "artifacts"
MAX_FLOW_DEPTH = 10

ACTION_SET = frozenset({
    "tap", "tap_any", "set_text", "scroll_to", "press_key", "launch",
    "long_press", "swipe", "pinch", "scroll", "scroll_to_end",
    "repeat", "if", "retry", "use", "assert", "wait_until",
    "wait", "capture", "screenshot", "log", "open_link", "assert_log",
})

# Steps that can change the screen. After one of them the UI tree the flow last
# dumped is stale, so ctx.last_tree is cleared (see _run_step).
_SCREEN_CHANGING = frozenset({
    "tap", "tap_any", "set_text", "scroll_to", "press_key", "launch", "wait",
    "long_press", "swipe", "pinch", "scroll", "scroll_to_end",
    "open_link", "assert_log",   # assert_log waits, so the screen may move on
})


def _uses_logs(steps: list, source_path: str, depth: int = 0) -> bool:
    """True when ``assert_log`` can be reached, so the run needs a start time."""
    if depth > MAX_FLOW_DEPTH:
        return False
    for step in steps:
        if not isinstance(step, dict):
            continue
        if "assert_log" in step:
            return True
        for key, fields in (("repeat", ("do",)), ("if", ("then", "else")), ("retry", ("do",))):
            cfg = step.get(key)
            if isinstance(cfg, dict) and any(
                    _uses_logs(cfg.get(f) or [], source_path, depth + 1) for f in fields):
                return True
        if isinstance(step.get("use"), dict):
            target = str(step["use"].get("flow", ""))
            if "${" in target:
                return True   # cannot tell which flow it will be
            from .library import load_use_target
            try:
                sub = load_use_target(target, source_path)
            except Exception:
                continue      # the step itself will fail
            if _uses_logs(sub.steps + sub.on_error, sub.source_path, depth + 1):
                return True
    return False


def run_flow(
    flow: FlowDef,
    inputs: dict | None = None,
    artifacts_dir: str | Path | None = None,
    _depth: int = 0,
    recovery_fn: Callable | None = None,
    resume_from: int | None = None,
    recovery_action: dict | None = None,
    test_patch: list | None = None,
    recovery: bool = False,
    run_id: str | None = None,
    max_iterations: int | None = None,
    validated: bool = False,
    initial_tree: str | None = None,
    caller: str = "",
    log_since: str | None = None,
) -> FlowResult:
    """Execute a parsed flow on the connected device.

    - ``inputs``: runtime values merged over flow ``vars`` defaults.
    - ``artifacts_dir``: where screenshots/logs land (default per-flow run dir).
    - ``recovery_fn``: deprecated — return-control now uses recovery_context.
    - ``resume_from``: step index to resume from (after AI recovery).
    - ``recovery_action``: action to apply before retrying the failed step.
    - ``test_patch``: patch ops applied to the in-memory flow for this run
      only. The flow file is never written.
    - ``recovery``: opt in to return-control. Only then does a failing step
      yield ``status="needs_recovery"`` + ``recovery_context``; otherwise a
      failure is plain ``failed``/``error`` (see FlowResult).
    - ``run_id``: ``recovery_context["run_id"]`` of the previous
      ``needs_recovery`` result. Required to resume: vars, earlier patches,
      history and the iteration count live in a server-side run record, never
      in client-sent data. Unknown/expired id -> ``failed``.
    - ``max_iterations``: recovery cap, fixed when the run record is created
      (bounded by ``recovery.HARD_MAX_RECOVERY_ITERATIONS``).
    - ``validated``: True when the caller already ran ``validate_flow`` on this
      exact flow and returned its errors (the MCP handlers do). The engine then
      skips its own pass, so a run validates once. Default False: engine
      callers that did not validate are validated here.
    - ``initial_tree``: the UI tree the calling flow last dumped (`use` passes
      it down, so a starts_on right after a condition costs no dump).
    - ``caller``: the calling `use` step, named in starts_on failure causes.
    - ``log_since``: device time the outermost flow started (`use` passes it
      down); taken here when needed by an ``assert_log``.
    """
    if _depth > MAX_FLOW_DEPTH:
        msg = f"flow nesting exceeded {MAX_FLOW_DEPTH}"
        return FlowResult(name=flow.name, status="error", error=msg,
                          failure={"index": 0, "action": "use", "label": flow.name,
                                   "cause": msg, "path": "use", "step_path": [0],
                                   "kind": "nesting"})

    if not validated:
        problems = validate_flow(flow, flow.source_path)
        if problems:
            return FlowResult(name=flow.name, status="invalid_flow",
                              error="; ".join(problems), errors=problems,
                              source_path=flow.source_path)

    # Size and wiring warnings are for the flow being run (not its use targets,
    # which run as their own flows). They never fail the run.
    static_warnings: list[str] = []
    if _depth == 0:
        from .library import flow_warnings
        static_warnings = flow_warnings(flow)

    from .. import recovery as rec

    # A resume is named by its run record. A caller that sends the run_id but no
    # index still resumes where the run paused: the record holds that index. An
    # unknown run_id fails below (unknown_run_message), it never starts over.
    if resume_from is None and run_id:
        found = rec.get_run(run_id)
        resume_from = found.get("resume_index", 0) if found is not None else 0

    is_resume = resume_from is not None
    run: dict | None = None          # server-side run record (see recovery.py)
    prefailure: dict | None = None
    if is_resume:
        # Check-and-claim under one lock: concurrent resumes cannot pass the cap.
        claimed, run = rec.claim_iteration(run_id, flow.name) if run_id else (False, None)
        if run is None:
            prefailure = {"index": int(resume_from), "action": "recovery",
                          "label": flow.name, "path": "recovery",
                          "cause": rec.unknown_run_message(run_id),
                          "step_path": [int(resume_from)], "kind": "recovery_run"}
        elif not claimed:
            prefailure = {"index": int(resume_from), "action": "recovery",
                          "label": flow.name, "path": "recovery",
                          "cause": "recovery iteration cap reached",
                          "step_path": [int(resume_from)],
                          "kind": "recovery_cap", "cap": run["cap"]}

    # All resumable state comes from the server record, never from the client.
    state = run if run is not None else {}
    patched_steps = list(state.get("patched_steps") or [])
    all_patches = list(state.get("patches") or [])
    recovery_actions = list(state.get("recovery_actions") or [])
    skipped_steps = list(state.get("skipped_steps") or [])
    healed_steps = list(state.get("self_healed_steps") or [])
    rerun_blocks = list(state.get("rerun_blocks") or [])

    # Suites (every top-level step a use): a paused piece, and the patches that
    # target steps inside pieces (step_path). Both live in the server record.
    suite = is_suite(flow.steps)
    paused = state.get("piece") if suite and run is not None else None
    piece_patches: dict = {int(k): list(v) for k, v in (state.get("piece_patches") or {}).items()}
    first_open = paused["index"] if paused is not None else None

    # Patches are in-memory only, so earlier iterations' patches are replayed
    # onto the freshly loaded flow before this call's own.
    if prefailure is None and all_patches:
        from .patch import apply_test_patch
        apply_test_patch(flow.steps, all_patches)
    if prefailure is None and test_patch:
        from .patch import apply_test_patch
        for op in test_patch:
            if isinstance(op, dict) and "step_path" in op:
                applied, perr = _apply_piece_patch(flow, op, piece_patches, first_open)
                if perr:
                    prefailure = {"index": int(resume_from) if is_resume else 0,
                                  "action": "test_patch", "label": "", "path": "test_patch",
                                  "cause": "test_patch failed: " + perr,
                                  "step_path": [int(resume_from) if is_resume else 0],
                                  "kind": "test_patch"}
                    break
                patched_steps.append({"op": op.get("op", ""), "step_path": list(op["step_path"]),
                                      "applied": applied})
                continue
            pr = apply_test_patch(flow.steps, [op])
            if pr.errors:
                prefailure = {"index": int(resume_from) if is_resume else 0,
                              "action": "test_patch", "label": "", "path": "test_patch",
                              "cause": "test_patch failed: " + "; ".join(pr.errors),
                              "step_path": [int(resume_from) if is_resume else 0],
                              "kind": "test_patch"}
                break
            all_patches.append(op)
            patched_steps.append({"op": op.get("op", ""),
                                  "step_index": op.get("step_index"),
                                  "applied": pr.applied[0] if pr.applied else ""})

    base = dict(flow.vars)
    if prefailure is None and (all_patches or test_patch):
        # A patch can introduce a misplaced key or unknown var: re-validate.
        pp = validate_flow(flow, flow.source_path)
        if pp:
            prefailure = {"index": int(resume_from) if is_resume else 0,
                          "action": "test_patch", "label": "", "path": "test_patch",
                          "cause": "test_patch produced an invalid flow: " + "; ".join(pp),
                          "step_path": [int(resume_from) if is_resume else 0],
                          "kind": "test_patch"}

    if run is not None:
        # Resume: the inputs bound on the first call come from the server record.
        input_values = dict(run.get("inputs") or {})
    else:
        input_values, in_problems = bind_inputs(flow.inputs, inputs, flow.vars)
        if in_problems:
            if is_resume:   # unknown run: already failed above, inputs are moot
                input_values = {}
            else:
                return FlowResult(name=flow.name, status="invalid_flow",
                                  error="; ".join(in_problems), errors=in_problems,
                                  source_path=flow.source_path)
    base.update(input_values)
    base.update(state.get("vars") or {})
    ctx = FlowContext(base, source_path=flow.source_path)
    ctx.last_tree = initial_tree
    ctx.log_since = state.get("log_since") or log_since
    if (ctx.log_since is None and prefailure is None
            and _uses_logs(flow.steps + flow.on_error, flow.source_path)):
        ctx.log_since = _device_time()

    run_dir = Path(artifacts_dir) if artifacts_dir else (
        DEFAULT_ARTIFACTS / f"{flow.name}_{int(time.time())}"
    )

    start = time.time()
    result = FlowResult(name=flow.name, artifacts_dir=str(run_dir),
                        source_path=flow.source_path)
    if is_resume and run is not None:
        result.resume_from = int(resume_from)   # where this call resumed

    failed_path = str(state.get("failed_path") or "")
    block_rerun = (prefailure is None and is_resume
                   and state.get("resume_scope") == "block"
                   and not (recovery_action and str(recovery_action.get("action", "")).lower() == "skip"))
    if block_rerun:
        rerun_blocks.append(failed_path.split(" > ")[0])
    if prefailure is None and is_resume and recovery_action is not None and paused is None:
        # (A paused piece applies its recovery_action at its own failed step.)
        from ..recovery import RecoveryAction, apply_recovery_action
        ra = RecoveryAction(action=recovery_action.get("action", ""),
                            params=recovery_action.get("params", {}))
        try:
            ra_result = apply_recovery_action(ra, strict=True)
        except Exception as exc:  # device/strict-read errors: report, never crash
            ra_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        entry = {"step_index": int(resume_from), "path": failed_path,
                 "action": ra.action, "params": ra.params,
                 "ok": bool(ra_result.get("ok"))}
        if not entry["ok"]:
            entry["error"] = ra_result.get("error", "")
        recovery_actions.append(entry)
        if not entry["ok"]:
            prefailure = {"index": int(resume_from), "action": ra.action,
                          "label": str(ra.params.get("label", "")),
                          "path": f"recovery_action {ra.action}",
                          "cause": f"recovery action '{ra.action}' failed: {entry['error']}",
                          "step_path": [int(resume_from)], "kind": "recovery_action"}

    rec_idx = int(resume_from) if is_resume else None
    skip = _is_skip(recovery_action)
    n_steps = len(flow.steps)
    screen_failure: dict | None = None
    screen_fatal = False
    if prefailure is None and flow.starts_on and (
            not is_resume or (rec_idx == -1 and not skip)):
        screen_failure, screen_fatal = _check_starts_on(flow.starts_on, ctx, caller)

    # Lists the run shows and records. A suite's pieces add to them as they finish.
    top_lists = {"recovery_actions": recovery_actions, "skipped_steps": skipped_steps,
                 "patched_steps": patched_steps, "self_healed_steps": healed_steps,
                 "rerun_blocks": rerun_blocks}
    sx: dict | None = None
    if prefailure is None and screen_failure is None:
        resume_at = rec.resolve_resume_index(resume_from, recovery_action)
        start_idx = min(max(resume_at or 0, 0), n_steps)
        if suite:
            if paused is not None:
                start_idx = paused["index"]   # the piece resumes at its own failed step
            outcomes, failed, recovery_ctx, sx = _run_suite(
                flow, ctx, run_dir, _depth, start=start_idx,
                prior=dict(state.get("suite") or {}), piece_patches=piece_patches,
                recovery=recovery, paused=paused, lists=top_lists,
                recovery_action=recovery_action if paused is not None else None,
            )
        else:
            outcomes, failed, recovery_ctx = _run_steps(
                flow.steps, ctx, run_dir, _depth, recovery_fn=recovery_fn,
                start_from=start_idx, build_context=recovery,
            )
        if (not suite and is_resume and resume_at is not None
                and resume_at > int(resume_from) and 0 <= int(resume_from) < len(flow.steps)):
            action_name, _ = _step_config(flow.steps[int(resume_from)])
            outcomes.insert(0, StepOutcome(
                index=int(resume_from), step_type=action_name, status="skipped",
                detail="skipped after recovery",
            ))
            skipped_steps.append(failed_path or _segment(
                action_name, _step_config(flow.steps[int(resume_from)])[1]))
        if is_resume and skip and rec_idx == -1:
            skipped_steps.append("starts_on")
        # Skipping a failed ends_on finishes the flow; any other action re-checks it.
        ends_skipped = is_resume and skip and rec_idx == n_steps
        if ends_skipped:
            skipped_steps.append("ends_on")
        if flow.ends_on and not failed and not ends_skipped:
            screen_failure, screen_fatal = _check_ends_on(flow.ends_on, ctx, n_steps)
        if screen_failure is not None:
            failed = True
    elif prefailure is None:
        outcomes, failed, recovery_ctx = [], True, None
    else:
        outcomes, failed, recovery_ctx = [], True, None
    if screen_failure is not None and recovery and not screen_fatal:
        recovery_ctx = _screen_recovery_context(flow, screen_failure)
    result.steps = outcomes
    result.optional_failures = _collect_optional(outcomes)
    result.warnings = static_warnings + _collect_notes(outcomes)
    if not suite:  # a suite's self-heals are reported by its pieces' lists
        healed_steps += _collect_healed(outcomes)
    # The paused piece's lists are shown now but not recorded: its record keeps them.
    extra = (sx or {}).get("paused_lists") or {}
    shown = {key: top_lists[key] + list(extra.get(key, [])) for key in top_lists}
    result.recovery_actions = shown["recovery_actions"]
    result.skipped_steps = shown["skipped_steps"]
    result.patched_steps = shown["patched_steps"]
    result.self_healed_steps = shown["self_healed_steps"]
    result.rerun_blocks = shown["rerun_blocks"]
    if suite:
        result.pieces = sx["pieces"] if sx is not None else _pending_pieces(flow.steps, 0)

    blocking = (((sx or {}).get("first")) if suite else _blocking(outcomes)) if failed else None
    # A bad test_patch or a recovery_action that did not work is the caller's
    # input problem, not the run's end: keep the run resumable so the agent can
    # resend the same recovery_context with a corrected patch/action (the
    # iteration it used still counts toward the cap).
    keep_run = (is_resume and run is not None and prefailure is not None
                and prefailure.get("kind") in ("test_patch", "recovery_action"))
    if keep_run:
        prefailure["resumable"] = True
        prefailure["cause"] += ("; the run is still resumable: resend the same "
                                "recovery_context with a corrected test_patch/recovery_action")
    if prefailure is not None:
        result.failure = prefailure
        result.error = prefailure["cause"]
    elif blocking is not None:
        result.failure = blocking.failure
        result.error = (blocking.failure or {}).get("cause") or blocking.detail
    elif screen_failure is not None:
        result.failure = screen_failure
        result.error = screen_failure["cause"]
    fatal = (blocking is not None and blocking.status == "error") or (
        screen_failure is not None and screen_fatal)

    if failed and recovery and recovery_ctx is not None and not fatal:
        result.status = "needs_recovery"
        rc = recovery_ctx.to_dict()
        fpath = (result.failure or {}).get("path", "")
        rc["failed_path"] = fpath
        # "block": the failure is inside a use/if/repeat/retry, and resuming
        # re-runs the whole block (its inner state is not resumable).
        scope = "block" if len((result.failure or {}).get("step_path", [])) > 1 else "step"
        if suite and scope == "block":
            scope = "piece_step"   # resume at the failed step inside the piece
        rc["resume_scope"] = scope
        if run is None:
            run = rec.create_run(flow.name, rec.effective_iteration_cap(max_iterations))
        run.update({
            "failed_path": fpath, "resume_scope": scope, "inputs": dict(input_values),
            "vars": json.loads(json.dumps(ctx.vars, default=str)),
            "patches": all_patches, "patched_steps": patched_steps,
            "recovery_actions": recovery_actions, "skipped_steps": skipped_steps,
            "self_healed_steps": healed_steps, "rerun_blocks": rerun_blocks,
            "log_since": ctx.log_since})
        if suite:
            if sx is None:
                suite_prior = {"outcomes": [], "pieces": []}   # failed before any piece ran
            elif sx["resume_prior"] is not None:
                suite_prior = sx["resume_prior"]               # paused: its piece is excluded
            else:
                suite_prior = {"outcomes": list(outcomes), "pieces": list(sx["pieces"])}
            run.update({"piece": sx["paused"] if sx else None,
                        "piece_patches": piece_patches, "suite": suite_prior})
        rc["run_id"] = run["id"]
        rc["vars"] = run["vars"]   # informational; the server record is what resume uses
        result.recovery_context = rc
        result.resume_from = recovery_ctx.failed_step_index
        run["resume_index"] = int(result.resume_from)   # the index a bare run_id resumes at
    elif failed:
        result.status = "error" if fatal else "failed"
        ctx.set("flow_error", flow.name)
        ctx.set("flow_error_cause", result.error)
        if flow.on_error and fatal and (result.failure or {}).get("kind") == "device_unreachable":
            # Cleanup needs a device; running it would just burn another timeout.
            result.on_error_skipped = "device_unreachable"
        elif flow.on_error:
            # on_error is cleanup/diagnostics: it never rescues the flow, and
            # its own outcome is reported apart from the failure it handles.
            err_steps, err_failed, _ = _run_steps(flow.on_error, ctx, run_dir,
                                                  _depth, build_context=False)
            result.on_error_ran = True
            result.on_error_steps = err_steps
            if err_failed:
                eb = _blocking(err_steps)
                result.on_error_failure = (eb.failure if eb else None) or {
                    "cause": "on_error step failed"}
    elif any(shown.values()):
        # Never a plain pass: the run needed recovery (self-heal included).
        result.status = "passed_after_recovery"
    elif result.optional_failures:
        result.status = "passed_with_failures"
    else:
        result.status = "passed"

    if (run is not None and result.status != "needs_recovery" and not run["exhausted"]
            and not keep_run):
        rec.drop_run(run["id"])   # the run ended; its id is no longer resumable

    result.elapsed_s = time.time() - start
    result.final_vars = ctx.vars
    result.last_tree = ctx.last_tree
    result.failure_tree = ctx.failed_tree
    return result


def _run_steps(steps: list, ctx: FlowContext, run_dir: Path,
               depth: int, recovery_fn: Callable | None = None,
               start_from: int | None = None,
               build_context: bool = True,
               ) -> tuple[list[StepOutcome], bool, object]:
    """Run a step list. Returns (outcomes, any_failed, recovery_context).

    Stops at the first non-optional failure, or at any ``error`` outcome
    (device lost: optional does not apply). Optional failures are recorded and
    execution continues. ``build_context`` additionally snapshots a
    RecoveryContext (device reads) for the failing step; only callers that
    asked for recovery want that cost.
    """
    from ..recovery import build_recovery_context

    outcomes: list[StepOutcome] = []
    skip_to = start_from if start_from is not None else 0

    for i, step in enumerate(steps):
        if i < skip_to:
            continue

        outcome, failed, fb_tried = _run_step(step, i, ctx, run_dir, depth)
        outcomes.append(outcome)

        if outcome.status == "error" or (failed and not step.get("optional")):
            if not build_context or outcome.status == "error":
                return outcomes, True, None
            action_name, cfg = _step_config(step)
            label = str(cfg.get("label") or (outcome.failure or {}).get("label") or "")
            recovery_ctx = build_recovery_context(
                error=outcome.detail,
                failed_action=outcome.step_type,
                failed_label=label,
                fallbacks_tried=fb_tried,
            )
            recovery_ctx.failed_step_index = i
            # Everything the AI needs to decide, without a second tree read:
            # what the step wanted, what it was looking for, what comes next.
            recovery_ctx.step_goal = str(step.get("goal") or step.get("name") or "")
            recovery_ctx.step_hint = str(step.get("hint") or "")
            if label:
                recovery_ctx.element = {"label": label, "search_type": "text",
                                        "search_value": label}
            recovery_ctx.remaining_steps = [_describe_step(s) for s in steps[i + 1:i + 6]]
            recovery_ctx.prior_attempts = [{"kind": "fallback", "result": t} for t in fb_tried]
            return outcomes, True, recovery_ctx

    return outcomes, False, None


# ---------------------------------------------------------------------------
# Screen checks: starts_on / ends_on
# ---------------------------------------------------------------------------


def _is_skip(recovery_action: dict | None) -> bool:
    return bool(recovery_action) and str(recovery_action.get("action", "")).lower() == "skip"


def _screen_failure(kind: str, index: int, cause: str) -> dict:
    """A failure record for starts_on / ends_on (index -1 / step count)."""
    return {"index": index, "action": kind, "label": "", "cause": cause,
            "path": kind, "step_path": [index], "kind": kind}


def _screen_cond(cond: dict, ctx) -> dict:
    """A screen condition with its variables rendered; timeout_s and gone dropped."""
    c = {k: v for k, v in cond.items() if k != "timeout_s"}
    if "gone" in c:
        c = {"not_element": c.pop("gone")}
    return ctx.render_dict(c, "screen")


def _check_starts_on(cond: dict, ctx, caller: str) -> tuple[dict | None, bool]:
    """Check the start screen once, with no waiting. Reuses the last dumped tree.

    Returns (failure or None, fatal). Fatal means the device is gone.
    """
    from .assertions import evaluate_condition
    try:
        c = _screen_cond(cond, ctx)
        ok, detail = _bounded(lambda: evaluate_condition(c, ctx, reuse_tree=True),
                              float(config.FLOW_STEP_TIMEOUT_S), "starts_on")
    except DeviceUnreachable as exc:
        return _screen_failure("device_unreachable", -1, str(exc)), True
    except Exception as exc:
        detail = str(exc)
        ok = False
    if ok:
        return None, False
    where = f" (called from {caller})" if caller else ""
    return _screen_failure("starts_on", -1,
                           f"flow started on the wrong screen: {detail}{where}"), False


def _check_ends_on(cond: dict, ctx, index: int) -> tuple[dict | None, bool]:
    """Wait (up to timeout_s, default 10) for the end screen after the last step.

    Every poll dumps the screen: the last action made the tree stale.
    Returns (failure or None, fatal).
    """
    from .assertions import evaluate_condition
    timeout = float(cond.get("timeout_s", 10))
    detail = ""

    def poll():
        nonlocal detail
        c = _screen_cond(cond, ctx)
        deadline = time.time() + timeout
        while True:
            ok, detail = evaluate_condition(c, ctx)
            if ok:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.8)

    try:
        ok = _bounded(poll, float(config.FLOW_STEP_TIMEOUT_S) + timeout, "ends_on")
    except DeviceUnreachable as exc:
        return _screen_failure("device_unreachable", index, str(exc)), True
    except Exception as exc:
        return _screen_failure("ends_on", index,
                               f"flow ended but its end screen is not showing: {exc}"), False
    if ok:
        return None, False
    return _screen_failure("ends_on", index,
                           f"flow ended but its end screen is not showing: {detail}"), False


def _screen_recovery_context(flow: FlowDef, failure: dict):
    """The recovery context for a starts_on / ends_on failure (same shape as a step's)."""
    from ..recovery import build_recovery_context
    index = int(failure["index"])
    rc = build_recovery_context(error=failure["cause"], failed_action=failure["kind"])
    rc.failed_step_index = index
    rc.step_goal = str(flow.description or "")
    rc.step_hint = ""
    # A failed starts_on has the whole flow ahead of it; a failed ends_on has nothing.
    upcoming = flow.steps[:5] if failure["kind"] == "starts_on" else []
    rc.remaining_steps = [_describe_step(s) for s in upcoming]
    rc.prior_attempts = []
    return rc


# ---------------------------------------------------------------------------
# Failure model
# ---------------------------------------------------------------------------


class _Nested(StepFailed):
    """A control-flow block failed because a step inside it did.

    Carries the innermost failure (so the cause and path survive the nesting)
    and the children that did run.
    """

    def __init__(self, message: str, failure: dict, children: list,
                 fatal: bool = False):
        super().__init__(message)
        self.failure = failure
        self.children = children
        self.fatal = fatal


def _blocking(outcomes: list) -> StepOutcome | None:
    """The outcome that stopped a step list, if any."""
    for o in reversed(outcomes):
        if o.status == "error" or (o.status == "failed" and not o.optional):
            return o
    return None


def _collect_optional(outcomes: list, prefix: str = "",
                      top: int | None = None) -> list[dict]:
    """Failed optional steps anywhere in the tree, with their nesting path."""
    found: list[dict] = []
    for o in outcomes:
        t = o.index if top is None else top
        seg = (prefix + " > " if prefix else "") + (o.segment or o.step_type)
        if o.status == "failed" and o.optional and o.failure:
            f = o.failure
            found.append({"index": t, "action": f.get("action", o.step_type),
                          "label": f.get("label", ""), "cause": f.get("cause", ""),
                          "path": (prefix + " > " if prefix else "") + f.get("path", seg)})
        if o.children:
            found.extend(_collect_optional(o.children, seg, t))
    return found


def _collect_notes(outcomes: list, prefix: str = "") -> list[str]:
    """Step notes at any depth, as "<step path>: <note>" one-liners."""
    found: list[str] = []
    for o in outcomes:
        seg = (prefix + " > " if prefix else "") + f"#{o.index} " + (o.segment or o.step_type)
        if o.note:
            found.append(f"{seg}: {o.note}")
        if o.children:
            found.extend(_collect_notes(o.children, seg))
    return found


def _collect_healed(outcomes: list, prefix: str = "",
                    top: int | None = None) -> list[dict]:
    """Steps (at any depth) that passed only because a fallback healed them."""
    found: list[dict] = []
    for o in outcomes:
        t = o.index if top is None else top
        seg = (prefix + " > " if prefix else "") + (o.segment or o.step_type)
        if o.self_healed:
            found.append({"index": t, "path": seg, "via": [
                x.split(" ->")[0] for x in o.fallbacks_tried if "-> ok" in x]})
        if o.children:
            found.extend(_collect_healed(o.children, seg, t))
    return found


def _target(action: str, cfg: dict) -> str:
    for key in ("label", "element", "not_element", "screen_has", "key", "var", "flow",
                "uri", "pattern", "package"):
        v = cfg.get(key)
        if v:
            return mask_uri(v) if key == "uri" else str(v)
    labels = cfg.get("labels")
    if labels:
        return " | ".join(str(x) for x in labels)
    return ""


def _segment(action: str, cfg: dict) -> str:
    target = _target(action, cfg)
    if action == "use":
        return f"use:{target}" if target else "use"
    if action in ("if", "repeat", "retry") or not target:
        return action
    return f"{action} '{target}'"


def _leaf_failure(index: int, action: str, cfg: dict, cause: str,
                  kind: str = "") -> dict:
    f = {"index": index, "action": action, "label": _target(action, cfg),
         "cause": cause, "path": _segment(action, cfg), "step_path": [index]}
    if kind:
        f["kind"] = kind
    return f


def _bounded(fn: Callable, timeout: float, what: str):
    """Run ``fn`` with a wall-clock budget; a hung device call cannot hang the run.

    The call runs on a daemon thread (context propagated, so per-call device
    routing still applies). On expiry the thread is abandoned and
    DeviceUnreachable is raised.
    """
    box: dict = {}
    run_ctx = contextvars.copy_context()

    def target():
        try:
            box["value"] = fn()
        except BaseException as exc:  # relayed to the caller below
            box["error"] = exc

    t = threading.Thread(target=lambda: run_ctx.run(target), daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise DeviceUnreachable(
            f"device unreachable: {what} did not finish within {timeout:g}s")
    if "error" in box:
        err = box["error"]
        if is_device_unreachable(err) and not isinstance(err, DeviceUnreachable):
            # ADB already reports the device gone: fail fast, keep the ADB message.
            raise DeviceUnreachable(
                f"device unreachable: {type(err).__name__}: {err}") from err
        raise err
    return box["value"]


def _step_budget(action: str, cfg) -> float:
    """Step timeout: the global budget plus any wait the step declares."""
    extra = 0.0
    try:
        if action == "wait":
            extra = float(cfg.get("seconds", 0))
        elif action == "wait_until":
            extra = float(cfg.get("timeout_s", 15))
        elif action == "assert_log":
            extra = float(cfg.get("timeout_s", 10))
    except (TypeError, ValueError, AttributeError):
        extra = 0.0
    return float(config.FLOW_STEP_TIMEOUT_S) + extra


_CONTAINERS = frozenset({"repeat", "if", "retry", "use"})


def _dispatch_bounded(action: str, step: dict, ctx: FlowContext,
                      run_dir: Path, depth: int):
    cfg = step[action]
    if action in _CONTAINERS:  # their children are bounded individually
        return _dispatch(action, cfg, ctx, run_dir, depth)
    return _bounded(lambda: _dispatch(action, cfg, ctx, run_dir, depth),
                    _step_budget(action, cfg), f"step '{action}'")


def _run_step(step: dict, index: int, ctx: FlowContext, run_dir: Path,
              depth: int) -> tuple[StepOutcome, bool, list[str]]:
    action_keys = [k for k in step.keys() if k in ACTION_SET]
    action = action_keys[0] if action_keys else "?"
    raw_cfg = step.get(action)
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    outcome = StepOutcome(index=index, step_type=action, name=step.get("name", ""),
                          optional=bool(step.get("optional")),
                          segment=_segment(action, cfg))
    start = time.time()
    fb_tried: list[str] = []
    failed = False
    notes_mark = len(ctx.notes)
    screen_tree: str | None = None
    ctx.failed_tree = None
    ctx.step_label = f"step {index} ({outcome.segment})"

    def record(exc: Exception) -> None:
        """Fill the failure fields of ``outcome`` from ``exc``."""
        nonlocal screen_tree
        screen_tree = getattr(exc, "screen_tree", None)
        if isinstance(exc, _Nested):
            inner = exc.failure
            failure = dict(inner)
            failure["index"] = index
            failure["path"] = f"{outcome.segment} > {inner.get('path', '')}"
            failure["step_path"] = [index] + list(inner.get("step_path", []))
            outcome.children = exc.children
            outcome.detail = f"{failure['path']}: {failure.get('cause', '')}"
            outcome.status = "error" if exc.fatal else "failed"
        else:
            cause = str(exc)
            if not isinstance(exc, StepFailed):
                cause = f"{type(exc).__name__}: {exc}"
            fatal = isinstance(exc, DeviceUnreachable)
            kind = ("device_unreachable" if fatal
                    else "unresolved_var" if isinstance(exc, UnresolvedVar) else "")
            failure = _leaf_failure(index, action, cfg, cause, kind=kind)
            outcome.children = []
            outcome.detail = cause
            outcome.status = "error" if fatal else "failed"
        outcome.failure = failure

    try:
        try:
            detail, captures, children = _dispatch_bounded(action, step, ctx, run_dir, depth)
            outcome.status = "passed"
            outcome.detail = detail
            outcome.captures = captures or {}
            outcome.children = children
        except UnresolvedVar as exc:
            record(exc)  # the flow text is wrong: no self-heal, no fallbacks
            failed = True
        except StepFailed as exc:
            # Fallbacks: the ones the step declares, else the ones derived from the
            # action (self-healing). `self_heal: false` opts out entirely.
            rcfg = _rendered_or_raw(ctx, step.get(action))
            fallbacks = step.get("fallbacks")
            if fallbacks is None:
                fallbacks = [] if step.get("self_heal") is False else _derived_fallbacks(action, rcfg)
            else:
                fallbacks = _rendered_or_raw(ctx, fallbacks)
            fb_tried = _bounded(
                lambda: _try_fallbacks(fallbacks, action, rcfg or {}, ctx),
                float(config.FLOW_STEP_TIMEOUT_S), f"fallbacks for '{action}'")
            if fb_tried and any("-> ok" in t for t in fb_tried):
                # A fallback succeeded — retry the primary action
                try:
                    detail, captures, children = _dispatch_bounded(action, step, ctx, run_dir, depth)
                    outcome.status = "passed"
                    outcome.self_healed = True
                    healed = ", ".join(t.split(" ->")[0] for t in fb_tried if "-> ok" in t)
                    outcome.detail = detail + (f" (self-healed: {healed})" if healed else " (recovered via fallback)")
                    outcome.captures = captures or {}
                    outcome.children = children
                except StepFailed as retry_exc:
                    record(retry_exc)
                    failed = True
            else:
                record(exc)
                failed = True
            outcome.fallbacks_tried = fb_tried
        except DeviceUnreachable:
            raise
        except Exception as exc:  # defensive — never crash the whole flow silently
            record(exc)
            failed = True
            outcome.fallbacks_tried = fb_tried
    except DeviceUnreachable as exc:
        record(exc)
        failed = True
        outcome.fallbacks_tried = fb_tried

    outcome.elapsed_s = time.time() - start
    if action in _SCREEN_CHANGING or fb_tried:
        ctx.last_tree = None  # the screen may have moved: the dumped tree is stale
    if fb_tried or not failed:
        ctx.failed_tree = None  # something ran after the failing lookup
    elif screen_tree:
        ctx.failed_tree = screen_tree
    # Drain the notes this step raised (children have already drained theirs).
    outcome.note = "; ".join(ctx.notes[notes_mark:])
    del ctx.notes[notes_mark:]
    return outcome, failed, fb_tried


def _step_config(step: dict) -> tuple[str, dict]:
    """The step's action name and its config mapping."""
    for key in step:
        if key in ACTION_SET:
            cfg = step.get(key)
            return key, cfg if isinstance(cfg, dict) else {}
    return "?", {}


_INDEXED_ACTIONS = frozenset({"tap", "long_press", "set_text", "scroll_to", "tap_any"})


def _step_index(action: str, cfg: dict):
    """The raw `index` a step gives, or None: capture keeps it inside `from`."""
    if action == "capture":
        src = cfg.get("from")
        return src.get("index") if isinstance(src, dict) else None
    if action in _INDEXED_ACTIONS:
        return cfg.get("index")
    return None


def _index_arg(action: str, value):
    """The normalized `index` for an action, or None; a bad value fails the step."""
    try:
        return normalize_index(value)
    except InvalidIndex as exc:
        raise StepFailed(f"{action}: {exc}")


def _index_kw(index) -> dict:
    """The `index=` keyword for an action, passed only when the step gives one."""
    return {} if index is None else {"index": index}


def _at_index(d: dict) -> str:
    """Step detail for an index that was given ('' when none)."""
    return f" (index {d['index']})" if d.get("index") is not None else ""


def _describe_step(step: dict) -> str:
    """One-line description of a pending step, for the recovery context."""
    action, cfg = _step_config(step)
    bits = []
    for key in ("label", "key", "values", "labels", "flow", "uri", "pattern", "package"):
        value = cfg.get(key)
        if value:
            bits.append(f"{key}={mask_uri(value) if key == 'uri' else value}")
    index = _step_index(action, cfg)
    if index not in (None, ""):
        bits.append(f"index={index}")
    if action == "wait" and cfg.get("seconds"):
        bits.append(f"seconds={cfg['seconds']}")
    text = f"{action} " + " ".join(str(b) for b in bits)
    return text.strip()[:100]


def _rendered_or_raw(ctx: FlowContext, value):
    """Render ``${var}`` in a step's config for fallbacks; fall back to the raw text."""
    try:
        if isinstance(value, dict):
            return ctx.render_dict(value)
        if isinstance(value, list):
            return ctx._render_any(value, "")
    except UnresolvedVar:
        pass
    return value


def _derived_fallbacks(action: str, cfg) -> list[dict]:
    from ..recovery import derive_fallbacks
    return derive_fallbacks(action, cfg)


def _try_fallbacks(fallbacks: list, action: str, cfg: dict,
                   ctx: FlowContext) -> list[str]:
    """Try each fallback defined for this step. Returns list of tried descriptions."""
    from ..recovery import execute_fallbacks
    from ..recovery import RecoveryContext

    if not fallbacks:
        return []

    recovery_ctx = RecoveryContext(failed_action=action,
                                   failed_label=str((cfg or {}).get("label") or ""),
                                   strict=True)
    return execute_fallbacks(fallbacks, recovery_ctx)


def _note_tiebreak(ctx: FlowContext, d: dict) -> None:
    """Queue a label-tiebreak note from an action's result onto the step."""
    if d.get("tiebreak"):
        ctx.notes.append(d["tiebreak"])


def _dispatch(action: str, cfg: dict, ctx: FlowContext, run_dir: Path,
              depth: int) -> tuple[str, dict, list[StepOutcome]]:
    """Execute one action. Returns (detail, captures, child_outcomes)."""
    if action not in _CONTAINERS:
        # Rendered right before the step runs, so earlier captures are visible.
        # Containers render their own fields lazily (see _do_*); their nested
        # step lists are never rendered here.
        cfg = ctx.render_dict(cfg, action)

    if action == "tap" and "label" not in cfg:
        d = _tap_xy(cfg["x"], cfg["y"])
        return f"tapped ({d['x']},{d['y']})", {}, []

    if action == "long_press":
        d = _long_press(cfg.get("label"), cfg.get("x"), cfg.get("y"),
                        int(cfg.get("duration_ms", 1000)),
                        **_index_kw(_index_arg(action, cfg.get("index"))))
        _note_tiebreak(ctx, d)
        return (f"long-pressed {d['target']}{_at_index(d)} "
                f"for {d['duration_ms']}ms"), {}, []

    if action == "swipe":
        d = _swipe(cfg)
        return (f"swiped ({d['x1']},{d['y1']}) -> ({d['x2']},{d['y2']}) "
                f"in {d['duration_ms']}ms"), {}, []

    if action == "pinch":
        d = _pinch(cfg)
        return f"pinched {d['direction']} at ({d['x']},{d['y']})", {}, []

    if action == "scroll":
        d = _scroll(cfg)
        return f"scrolled {d['direction']}", {}, []

    if action == "scroll_to_end":
        d = _scroll_to_end(cfg.get("direction", "down"),
                           int(cfg.get("max_scrolls", 15)))
        return (f"scrolled {d['direction']} {d['scrolls']}x"
                f"{' (end reached)' if d['reached_end'] else ' (limit hit)'}"), {}, []

    if action == "tap":
        d = _tap_label(cfg["label"], **_index_kw(_index_arg(action, cfg.get("index"))))
        _note_tiebreak(ctx, d)
        return f"tapped '{d['label']}'{_at_index(d)} at ({d['x']},{d['y']})", {}, []

    if action == "tap_any":
        d = _tap_any(cfg["labels"], **_index_kw(_index_arg(action, cfg.get("index"))))
        _note_tiebreak(ctx, d)
        return f"tapped '{d['label']}'{_at_index(d)} (tried: {d['tried']})", {}, []

    if action == "set_text":
        d = _set_text(cfg["label"], cfg["value"],
                      hide_keyboard=cfg.get("hide_keyboard", True),
                      **_index_kw(_index_arg(action, cfg.get("index"))))
        _note_tiebreak(ctx, d)
        return (f"set '{d['label']}'{_at_index(d)} = '{d['value']}' "
                f"(keyboard: {d['hide_method']})"), {}, []

    if action == "scroll_to":
        d = _scroll_to(cfg["label"], cfg.get("direction", "down"),
                       cfg.get("max_scrolls", 8), cfg.get("tap", False),
                       **_index_kw(_index_arg(action, cfg.get("index"))))
        _note_tiebreak(ctx, d)
        extra = ", tapped" if d["tapped"] else ""
        return f"scrolled {d['scrolls']}x to '{d['label']}'{_at_index(d)}{extra}", {}, []

    if action == "press_key":
        d = _press_key(cfg["key"])
        return f"pressed {d['key']} (code={d['code']})", {}, []

    if action == "launch":
        d = _launch(cfg["package"], stop_first=bool(cfg.get("stop_first", False)),
                    clear_data=bool(cfg.get("clear_data", False)))
        return f"launched {d['package']} ({d['status']})", {}, []

    if action == "open_link":
        d = _open_link(cfg["uri"], cfg.get("package"))
        return f"opened link ({d['activity']})", {}, []

    if action == "assert_log":
        d = _assert_log(cfg, ctx.log_since)
        return f"assert_log ok — {d['matches']} line(s) matched /{d['pattern']}/", {}, []

    if action == "wait":
        time.sleep(float(cfg["seconds"]))
        return f"waited {cfg['seconds']}s", {}, []

    if action == "wait_until":
        cond = {k: v for k, v in cfg.items() if k != "timeout_s"}
        if "gone" in cond:
            cond = {"not_element": cond.pop("gone")}
        d = _wait_until(cond, timeout_s=float(cfg.get("timeout_s", 15)), ctx=ctx)
        return f"condition met after {d['elapsed_s']}s — {d['detail']}", {}, []

    if action == "capture":
        d = _capture(cfg["var"], cfg["from"]["label"],
                     attr=cfg.get("attr", "text"),
                     **_index_kw(_index_arg(action, cfg["from"].get("index"))))
        _note_tiebreak(ctx, d)
        ctx.set(d["var"], d["value"])
        return f"{d['var']} = {d['value']!r} (from '{d['label']}')", \
            {d["var"]: d["value"]}, []

    if action == "assert":
        d = _assert(cfg, ctx)
        return f"assert ok — {d['detail']}", {}, []

    if action == "screenshot":
        d = _screenshot(cfg["to"], run_dir)
        return f"screenshot saved to {d['path']}", {}, []

    if action == "log":
        return cfg["message"], {}, []

    if action == "repeat":
        return _do_repeat(cfg, ctx, run_dir, depth)

    if action == "if":
        return _do_if(cfg, ctx, run_dir, depth)

    if action == "retry":
        return _do_retry(cfg, ctx, run_dir, depth)

    if action == "use":
        return _do_use(cfg, ctx, run_dir, depth)

    raise StepFailed(f"unknown action '{action}'")


# ---------------------------------------------------------------------------
# Control flow
# ---------------------------------------------------------------------------


def _raise_nested(sub: list, children: list, fallback: str):
    """Fail a block with the innermost cause of the step that stopped ``sub``."""
    blk = _blocking(sub)
    if blk is not None and blk.failure:
        raise _Nested(blk.failure.get("cause", fallback), blk.failure,
                      children, fatal=blk.status == "error")
    raise StepFailed(fallback)


def _do_repeat(cfg: dict, ctx: FlowContext, run_dir: Path,
               depth: int) -> tuple[str, dict, list[StepOutcome]]:
    """repeat: times (fixed) or until/while (condition-driven, max_iterations)."""
    do_steps = cfg["do"]
    max_iterations = int(ctx.render(cfg.get("max_iterations", 20), "repeat.max_iterations"))
    children: list[StepOutcome] = []

    if "times" in cfg:
        count = int(ctx.render(cfg["times"], "repeat.times"))
        for _ in range(count):
            sub, failed, _ = _run_steps(do_steps, ctx, run_dir, depth + 1, build_context=False)
            children.extend(sub)
            if failed:
                _raise_nested(sub, children, f"repeat (times={count}) failed")
        return f"repeat x{count}: {len(children)} steps", {}, children

    # condition-driven loop
    raw_cond = cfg.get("while") or cfg.get("until")
    if not isinstance(raw_cond, dict):
        raise StepFailed("repeat needs 'while' or 'until' condition")
    iterations = 0
    while True:
        from .assertions import evaluate_condition
        cond = ctx.render_dict(raw_cond, "repeat.while" if "while" in cfg else "repeat.until")
        ok, detail = evaluate_condition(cond, ctx)
        should_run = ok if "while" in cfg else not ok
        if not should_run:
            return (f"condition-loop: {iterations} iterations, "
                    f"stopped on '{detail}'"), {}, children
        sub, failed, _ = _run_steps(do_steps, ctx, run_dir, depth + 1, build_context=False)
        children.extend(sub)
        if failed:
            _raise_nested(sub, children,
                          f"repeat condition-loop failed on iteration {iterations + 1}")
        iterations += 1
        if iterations >= max_iterations:
            raise StepFailed(f"repeat exceeded max_iterations={max_iterations}")


def _do_if(cfg: dict, ctx: FlowContext, run_dir: Path,
           depth: int) -> tuple[str, dict, list[StepOutcome]]:
    from .assertions import evaluate_condition
    if "condition" in cfg:
        cond = ctx.render_dict(cfg["condition"], "if.condition")
    else:
        cond = ctx.render_dict({k: v for k, v in cfg.items() if k not in ("then", "else")}, "if")
    ok, detail = evaluate_condition(cond, ctx)
    branch = cfg.get("then") if ok else cfg.get("else", [])
    sub, failed, _ = _run_steps(branch, ctx, run_dir, depth + 1, build_context=False)
    if failed:
        _raise_nested(sub, sub, f"if-{('then' if ok else 'else')} branch failed — {detail}")
    return f"if ({detail}) → {'then' if ok else 'else'}: {len(sub)} steps", {}, sub


def _do_retry(cfg: dict, ctx: FlowContext, run_dir: Path,
              depth: int) -> tuple[str, dict, list[StepOutcome]]:
    times = int(ctx.render(cfg.get("times", 3), "retry.times"))
    do_steps = cfg["do"]
    children: list[StepOutcome] = []
    sub: list = []
    for attempt in range(1, times + 1):
        sub, failed, _ = _run_steps(do_steps, ctx, run_dir, depth + 1, build_context=False)
        children.extend(sub)
        if not failed:
            return f"retry succeeded on attempt {attempt}", {}, children
        blk = _blocking(sub)
        if blk is not None and (blk.status == "error"
                                or (blk.failure or {}).get("kind") == "unresolved_var"):
            break  # device lost / flow text wrong: retrying cannot help
    _raise_nested(sub, children, f"retry failed after {times} attempts")


def _call_piece(cfg: dict, ctx: FlowContext, run_dir: Path, depth: int, *,
                recovery: bool = False, patches: list | None = None,
                resume: dict | None = None):
    """Load and run one `use` target, or resume its paused run.

    ``patches`` are the suite's step_path ops for this piece (step_index form);
    ``resume`` is {step_index, run_id, action} for a piece paused mid-run.
    Returns (target, sub_flow, result).
    """
    from .library import load_use_target
    from .patch import apply_test_patch
    target = ctx.render(cfg["flow"], "use.flow")
    # A relative target is first looked up next to the including flow file.
    sub_flow = load_use_target(target, ctx.source_path)
    if patches:
        apply_test_patch(sub_flow.steps, patches)
    if resume is not None:
        # Inputs, vars and the iteration count come from the piece's own record.
        sub_result = run_flow(sub_flow, artifacts_dir=run_dir, _depth=depth + 1,
                              resume_from=resume["step_index"], run_id=resume["run_id"],
                              recovery_action=resume.get("action"), recovery=True,
                              initial_tree=ctx.last_tree, caller=ctx.step_label,
                              log_since=ctx.log_since)
        return target, sub_flow, sub_result
    sub_inputs = {k: ctx.render(v, f"use.with.{k}") if isinstance(v, str) else v
                  for k, v in (cfg.get("with") or {}).items()}
    sub_result = run_flow(sub_flow, inputs=sub_inputs,
                          artifacts_dir=run_dir, _depth=depth + 1,
                          initial_tree=ctx.last_tree, caller=ctx.step_label,
                          recovery=recovery, log_since=ctx.log_since)
    return target, sub_flow, sub_result


def _do_use(cfg: dict, ctx: FlowContext, run_dir: Path,
            depth: int) -> tuple[str, dict, list[StepOutcome]]:
    target, sub_flow, sub_result = _call_piece(cfg, ctx, run_dir, depth)
    ctx.last_tree = sub_result.last_tree  # the sub-flow's screen is ours now
    if not sub_result.ok:
        if sub_result.failure:
            raise _Nested(sub_result.failure.get("cause", sub_result.error),
                          sub_result.failure, sub_result.steps,
                          fatal=sub_result.status == "error")
        raise StepFailed(f"sub-flow '{target}' {sub_result.status}: {sub_result.error}")
    # outputs: the sub-flow's listed vars, copied to the caller and shown as captures.
    captures: dict = {}
    for name in sub_flow.outputs:
        value = str(sub_result.final_vars.get(name, ""))
        ctx.set(name, value)
        captures[name] = value
    return f"sub-flow '{target}' passed", captures, sub_result.steps


# ---------------------------------------------------------------------------
# Suites: pieces, per-piece results, resume inside a piece
# ---------------------------------------------------------------------------


class _PausedPiece:
    """The recovery_context of a suite paused inside a piece.

    It is the piece's own context, re-indexed to the suite's step. The piece's
    run record (``run_id``) is kept server-side; only the suite's id is returned.
    """

    def __init__(self, data: dict, index: int):
        self.data = data
        self.failed_step_index = index

    def to_dict(self) -> dict:
        return dict(self.data, failed_step_index=self.failed_step_index)


def _piece_target(step) -> str:
    cfg = step.get("use") if isinstance(step, dict) else None
    return str(cfg.get("flow", "")) if isinstance(cfg, dict) else ""


def _pending_pieces(steps: list, start: int) -> list[dict]:
    """The pieces from ``start`` on, none of which ran."""
    return [{"name": _piece_target(s), "status": "not_run"} for s in steps[start:]]


def _piece_failure(index: int, seg: str, inner: dict, cause: str) -> dict:
    """A piece's failure as the suite reports it: the piece's own failure, re-indexed."""
    if inner:
        f = dict(inner)
        f["index"] = index
        inner_path = inner.get("path", "")
        f["path"] = f"{seg} > {inner_path}" if inner_path else seg
        f["step_path"] = [index] + list(inner.get("step_path", []))
        return f
    return {"index": index, "action": "use", "label": "", "cause": cause or "piece failed",
            "path": seg, "step_path": [index]}


def _lists_of(res: FlowResult, seg: str, keys) -> dict:
    """A piece's recovery lists, with the piece's path in front of each path-like entry."""
    out: dict = {}
    for key in keys:
        items = list(getattr(res, key))
        if key == "skipped_steps" or key == "rerun_blocks":
            items = [f"{seg} > {x}" for x in items]
        elif key in ("recovery_actions", "self_healed_steps"):
            items = [dict(e, path=f"{seg} > {e.get('path', '')}") for e in items]
        out[key] = items
    return out


def _apply_piece_patch(flow: FlowDef, op: dict, piece_patches: dict,
                       first_open: int | None) -> tuple[str, str]:
    """Check one step_path op and, if it is valid, record it for its piece.

    ``step_path`` is ``[piece_index, step_index]`` and replaces ``step_index``.
    The op is applied to a fresh load of the piece, and the piece is validated,
    so a bad op fails the call before any step runs. Returns (applied, error).
    """
    from .library import load_use_target
    from .patch import apply_test_patch
    if not is_suite(flow.steps):
        return "", "step_path needs a suite: every top-level step must be a use"
    if "step_index" in op:
        return "", "give step_path or step_index, not both"
    sp = op.get("step_path")
    if not (isinstance(sp, list) and len(sp) == 2
            and all(isinstance(x, int) and not isinstance(x, bool) for x in sp)):
        return "", "step_path must be [piece_index, step_index]"
    k, j = sp
    if not 0 <= k < len(flow.steps):
        return "", f"piece index {k} out of range (0..{len(flow.steps) - 1})"
    if first_open is not None and k < first_open:
        return "", f"piece {k} already ran in this run"
    inner = {key: val for key, val in op.items() if key != "step_path"}
    inner["step_index"] = j
    ops = list(piece_patches.get(k, [])) + [inner]
    try:
        piece = load_use_target(_piece_target(flow.steps[k]), flow.source_path)
    except Exception as exc:
        return "", f"piece {k}: cannot load '{_piece_target(flow.steps[k])}': {exc}"
    pr = apply_test_patch(piece.steps, ops)
    if pr.errors:
        return "", f"piece {k}: " + "; ".join(pr.errors)
    problems = validate_flow(piece, piece.source_path)
    if problems:
        return "", f"piece {k} would be invalid: " + "; ".join(problems)
    piece_patches.setdefault(k, []).append(inner)
    return f"piece {k}: {pr.applied[-1]}", ""


def _run_suite(flow: FlowDef, ctx: FlowContext, run_dir: Path, depth: int, *,
               start: int, prior: dict, piece_patches: dict, recovery: bool,
               paused: dict | None, lists: dict, recovery_action: dict | None):
    """Run a suite's pieces from ``start``. Returns (outcomes, failed, recovery_ctx, sx).

    ``prior`` holds the outcomes and pieces of an earlier call of this run.
    ``lists`` are the top-level recovery lists; each finished piece adds its own.
    ``sx`` carries ``pieces`` (one entry per piece), ``first`` (the first failing
    outcome), and on a pause: ``paused`` (the piece's run), ``paused_lists``
    (its lists, shown only), ``resume_prior`` (what a resume starts from).

    On a failure the suite stops, unless ``continue_on_failure``: then it goes on
    to the next piece. A piece whose starts_on does not hold is ``blocked``.
    With recovery on, a failed piece pauses the run instead (needs_recovery).
    """
    steps = flow.steps
    cont = bool(flow.continue_on_failure)
    outcomes = list(prior.get("outcomes") or [])
    pieces = list(prior.get("pieces") or [])
    sx: dict = {"pieces": pieces, "first": None, "paused": None,
                "paused_lists": None, "resume_prior": None}
    failed = False
    last = start - 1
    for k in range(start, len(steps)):
        last = k
        step = steps[k]
        cfg = step["use"] if isinstance(step.get("use"), dict) else {}
        optional = bool(step.get("optional"))
        seg = _segment("use", cfg)
        name = str(step.get("name", ""))
        ctx.step_label = f"step {k} ({seg})"
        resume = None
        if paused is not None and k == paused["index"]:
            resume = {"step_index": paused["step_index"], "run_id": paused["run_id"],
                      "action": recovery_action}
        t0 = time.time()
        target = _piece_target(step)
        res = None
        fatal = False
        err: Exception | None = None
        try:
            target, sub, res = _call_piece(cfg, ctx, run_dir, depth,
                                           recovery=recovery and not optional,
                                           patches=piece_patches.get(k), resume=resume)
        except DeviceUnreachable as exc:
            fatal, err = True, exc
        except Exception as exc:  # a missing piece, a bad input: this piece failed
            err = exc
        elapsed = round(time.time() - t0, 3)

        if res is None:
            cause = (str(err) if isinstance(err, (StepFailed, DeviceUnreachable))
                     else f"{type(err).__name__}: {err}")
            kind = ("device_unreachable" if fatal
                    else "unresolved_var" if isinstance(err, UnresolvedVar) else "")
            failure = _leaf_failure(k, "use", cfg, cause, kind=kind)
            status = "error" if fatal else "failed"
            piece_status = status
            outcome = StepOutcome(index=k, step_type="use", name=name, optional=optional,
                                  status=status, detail=f"{failure['path']}: {cause}",
                                  elapsed_s=elapsed, failure=failure, segment=seg)
        elif res.status == "needs_recovery":
            failure = _piece_failure(k, seg, res.failure or {}, res.error)
            outcome = StepOutcome(index=k, step_type="use", name=name, optional=optional,
                                  status="failed", detail=f"{failure['path']}: {failure['cause']}",
                                  elapsed_s=elapsed, children=res.steps, failure=failure,
                                  segment=seg)
            rc = dict(res.recovery_context or {})
            rc["failed_step_path"] = list(failure["step_path"])
            sx["paused"] = {"index": k, "step_index": int(res.resume_from),
                            "run_id": rc["run_id"]}
            sx["paused_lists"] = _lists_of(res, seg, lists)
            sx["recovery_ctx"] = _PausedPiece(rc, k)
            ctx.last_tree = res.last_tree
            sx["resume_prior"] = {"outcomes": list(outcomes), "pieces": list(pieces)}
            outcomes.append(outcome)
            pieces.append({"name": target, "status": "needs_recovery",
                           "elapsed_s": elapsed, "failure": failure})
            sx["first"] = sx["first"] or outcome
            failed = True
            break
        else:
            failure = None
            if res.ok:
                piece_status = res.status
                captures: dict = {}
                for var in sub.outputs:   # outputs: copied to the suite, as `use` does
                    value = str(res.final_vars.get(var, ""))
                    ctx.set(var, value)
                    captures[var] = value
                status = "passed"
                outcome = StepOutcome(index=k, step_type="use", name=name, optional=optional,
                                      status=status, detail=f"sub-flow '{target}' passed",
                                      elapsed_s=elapsed, captures=captures,
                                      children=res.steps, segment=seg)
            else:
                if res.status == "error":
                    piece_status = "error"
                elif cont and (res.failure or {}).get("kind") == "starts_on":
                    piece_status = "blocked"
                else:
                    piece_status = "failed"
                failure = _piece_failure(k, seg, res.failure or {},
                                         res.error or f"sub-flow '{target}' {res.status}")
                outcome = StepOutcome(index=k, step_type="use", name=name, optional=optional,
                                      status="error" if piece_status == "error" else "failed",
                                      detail=f"{failure['path']}: {failure['cause']}"
                                      if piece_status != "blocked"
                                      else f"blocked: {failure['cause']}",
                                      elapsed_s=elapsed, children=res.steps,
                                      failure=failure, segment=seg)
            for key, items in _lists_of(res, seg, lists).items():  # the run's lists
                lists[key].extend(items)
            ctx.last_tree = res.last_tree

        outcomes.append(outcome)
        entry = {"name": target, "status": piece_status,
                 "elapsed_s": elapsed}
        if failure is not None:
            entry["failure"] = failure
        pieces.append(entry)
        if piece_status in ("passed", "passed_after_recovery", "passed_with_failures"):
            continue
        if optional and piece_status != "error":
            continue   # an optional piece's failure is reported, not a stop
        failed = True
        if sx["first"] is None:
            sx["first"] = outcome
        if piece_status == "error" or not cont:
            break

    # Pieces after a stop did not run. They are listed, so every piece has a line.
    if last + 1 < len(steps):
        pieces.extend(_pending_pieces(steps, last + 1))
    sx["pieces"] = pieces
    return outcomes, failed, sx.get("recovery_ctx"), sx
