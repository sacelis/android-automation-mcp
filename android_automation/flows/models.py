from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


def is_suite(steps) -> bool:
    """A suite: a flow whose top-level steps are all `use` (FLOWS.md "Pieces and suites")."""
    return bool(steps) and all(isinstance(s, dict) and "use" in s for s in steps)


@dataclass
class FlowDef:
    """Parsed + validated flow definition."""
    name: str = ""
    description: str = ""
    inputs: dict = field(default_factory=dict)          # name -> type hint
    vars: dict = field(default_factory=dict)            # defaults, may use ${}
    steps: list = field(default_factory=list)           # list[dict]
    on_error: list = field(default_factory=list)        # list[dict]
    source_path: str = ""                               # where it was loaded from
    starts_on: Optional[dict] = None                    # screen condition checked before step 0
    ends_on: Optional[dict] = None                      # screen condition waited for after the last step
    outputs: list = field(default_factory=list)         # vars copied to the caller after `use`
    max_steps: Optional[int] = None                     # per-flow size limit (warning only)
    continue_on_failure: bool = False                   # suites only: go on after a failed piece
    covers: list = field(default_factory=list)          # path globs, for the CLI's change selection

    def to_dict(self) -> dict:
        d = {
            "name": self.name,
            "description": self.description,
            "inputs": self.inputs,
            "vars": self.vars,
            "step_count": len(self.steps),
            "source_path": self.source_path,
        }
        if self.starts_on is not None:
            d["starts_on"] = self.starts_on
        if self.ends_on is not None:
            d["ends_on"] = self.ends_on
        if self.outputs:
            d["outputs"] = self.outputs
        if self.max_steps is not None:
            d["max_steps"] = self.max_steps
        if self.covers:
            d["covers"] = self.covers
        return d


@dataclass
class StepOutcome:
    """Outcome of a single executed step (or control-flow block)."""
    index: int = 0
    step_type: str = ""                                 # tap / set_text / repeat / ...
    name: str = ""                                      # optional step name
    status: str = "passed"                              # passed | failed | error | skipped
    detail: str = ""
    elapsed_s: float = 0.0
    captures: dict = field(default_factory=dict)        # vars set during this step
    children: list = field(default_factory=list)        # nested StepOutcome for blocks
    fallbacks_tried: list = field(default_factory=list) # fallback descriptions attempted
    optional: bool = False                              # step was marked optional
    segment: str = ""                                   # path label, e.g. "use:login" / "tap 'Pay'" (not serialized)
    failure: Optional[dict] = None                      # innermost failure (see engine) when failed/error
    self_healed: bool = False                           # passed only after a fallback succeeded
    note: str = ""                                      # one-line report, e.g. a label tiebreak

    def to_dict(self) -> dict:
        d = {
            "index": self.index,
            "step_type": self.step_type,
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "elapsed_s": round(self.elapsed_s, 3),
            "captures": self.captures,
            "children": [c.to_dict() for c in self.children],
            "fallbacks_tried": self.fallbacks_tried,
        }
        if self.optional:
            d["optional"] = True
        if self.failure:
            d["failure"] = self.failure
        if self.self_healed:
            d["self_healed"] = True
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class FlowResult:
    """Result of running a flow.

    ``status``: ``passed`` | ``passed_with_failures`` (ok, but optional steps
    failed) | ``passed_after_recovery`` (ok, but a step was skipped, a recovery
    action or test_patch was used, or a step self-healed) | ``failed`` (a step failed) | ``error`` (the run could not
    complete: device unreachable, nesting too deep) | ``needs_recovery``
    (only when the caller asked for recovery) | ``invalid_flow`` (failed
    validation or input binding before any step ran). ``ok`` is the one boolean to
    branch on; ``failure`` says what failed whenever ``ok`` is false.
    """
    name: str = ""
    status: str = "passed"
    steps: list = field(default_factory=list)           # list[StepOutcome]
    final_vars: dict = field(default_factory=dict)
    error: str = ""
    elapsed_s: float = 0.0
    artifacts_dir: str = ""
    source_path: str = ""
    recovery_context: Optional[dict] = None             # only when recovery was requested
    resume_from: Optional[int] = None                   # step index to resume from
    failure: Optional[dict] = None                      # innermost failing step + nesting path
    optional_failures: list = field(default_factory=list)  # failed optional steps (dicts)
    on_error_ran: bool = False
    on_error_steps: list = field(default_factory=list)  # list[StepOutcome]
    on_error_failure: Optional[dict] = None
    on_error_skipped: str = ""                          # reason on_error did not run
    recovery_actions: list = field(default_factory=list)   # {step_index, path, action, params, ok, error?}
    skipped_steps: list = field(default_factory=list)      # paths of steps skipped by recovery
    patched_steps: list = field(default_factory=list)      # {op, step_index, applied} (in-memory only)
    self_healed_steps: list = field(default_factory=list)  # {index, path, via}
    rerun_blocks: list = field(default_factory=list)       # block paths re-run by a resume
    pieces: Optional[list] = None                          # suites only: one entry per piece
    errors: list = field(default_factory=list)          # validation errors (status invalid_flow)
    warnings: list = field(default_factory=list)        # "<step path>: <note>" one-liners (non-fatal)
    # The tree the last condition evaluation dumped (engine-internal, never serialized).
    last_tree: Optional[str] = None
    failure_tree: Optional[str] = None                  # screen the run failed on; not serialized

    @property
    def ok(self) -> bool:
        return self.status in ("passed", "passed_with_failures", "passed_after_recovery")

    def to_dict(self) -> dict:
        d = {
            "name": self.name,
            "status": self.status,
            "ok": self.ok,
            "error": self.error,
            "elapsed_s": round(self.elapsed_s, 3),
            "artifacts_dir": self.artifacts_dir,
            "source_path": self.source_path,
            "step_count": len(self.steps),
            "passed_steps": sum(1 for s in self.steps if s.status == "passed"),
            "failed_steps": sum(1 for s in self.steps if s.status == "failed"),
            "optional_failures": len(self.optional_failures),
            "steps": [s.to_dict() for s in self.steps],
            "final_vars": self.final_vars,
            "recovery_context": self.recovery_context,
            "resume_from": self.resume_from,
        }
        if self.failure:
            d["failure"] = self.failure
        d["recovered"] = self.status == "passed_after_recovery"
        for key in ("recovery_actions", "skipped_steps", "patched_steps", "self_healed_steps",
                    "rerun_blocks"):
            if getattr(self, key):
                d[key] = getattr(self, key)
        if self.pieces is not None:
            d["pieces"] = self.pieces
        if self.errors:
            d["errors"] = self.errors
        if self.warnings:
            d["warnings"] = self.warnings
        if self.optional_failures:
            d["optional_failure_details"] = self.optional_failures
        if self.on_error_skipped:
            d["on_error"] = {"ran": False, "skipped_reason": self.on_error_skipped}
        elif self.on_error_ran:
            d["on_error"] = {
                "ran": True,
                "ok": self.on_error_failure is None,
                "steps": [s.to_dict() for s in self.on_error_steps],
                **({"failure": self.on_error_failure} if self.on_error_failure else {}),
            }
        return d
