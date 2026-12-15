from __future__ import annotations

import sys
from pathlib import Path

from .. import config
from .models import FlowDef
from .parser import parse_flow_file

# Priority search dirs for flows referenced by bare name.
# 1. <cwd>/flows
# 2. ~/.android-automation/flows
# 3. <repo root>/flows (package lives in android_automation/)
USER_FLOWS = Path.home() / ".android-automation" / "flows"


def _repo_root() -> Path:
    """The directory containing android_automation/ (i.e. the repo root)."""
    from .. import __file__ as pkg_file  # type: ignore
    return Path(pkg_file).resolve().parent.parent


def flow_search_dirs() -> list[Path]:
    """The directories flows are searched in.

    ``ANDROID_AUTOMATION_FLOWS_DIR`` set: that one folder is the only search dir.
    Unset: the cwd ``flows/``, the user dir and the repo ``flows/`` (those that exist).
    """
    if config.FLOWS_DIR:
        folder = Path(config.FLOWS_DIR).expanduser()
        return [folder] if folder.is_dir() else []
    dirs = []
    for p in (Path.cwd() / "flows", USER_FLOWS, _repo_root() / "flows"):
        if p.is_dir():
            dirs.append(p)
    return dirs


def _stem(target: str) -> str:
    """A flow reference as its name: ``sub/login.yaml`` -> ``login``."""
    name = Path(str(target)).name
    return name[:-len(".yaml")] if name.endswith(".yaml") else name


def _uses_in(steps: list) -> list[str]:
    """Every `use` target in a step tree (nested blocks included), in order."""
    found: list[str] = []
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        for key, cfg in step.items():
            if key == "use" and isinstance(cfg, dict) and cfg.get("flow"):
                found.append(str(cfg["flow"]))
            elif key in ("repeat", "retry") and isinstance(cfg, dict):
                found += _uses_in(cfg.get("do") or [])
            elif key == "if" and isinstance(cfg, dict):
                found += _uses_in(cfg.get("then") or []) + _uses_in(cfg.get("else") or [])
    return found


def count_steps(steps: list) -> int:
    """Steps in a step tree, nested blocks included. A `use` counts as one step."""
    total = 0
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        total += 1
        for key, cfg in step.items():
            if key in ("repeat", "retry") and isinstance(cfg, dict):
                total += count_steps(cfg.get("do") or [])
            elif key == "if" and isinstance(cfg, dict):
                total += count_steps(cfg.get("then") or []) + count_steps(cfg.get("else") or [])
    return total


def _captured_vars(steps: list) -> set[str]:
    """Variable names a `capture` step sets anywhere in a step tree."""
    names: set[str] = set()
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        for key, cfg in step.items():
            if key == "capture" and isinstance(cfg, dict) and cfg.get("var"):
                names.add(str(cfg["var"]))
            elif key in ("repeat", "retry") and isinstance(cfg, dict):
                names |= _captured_vars(cfg.get("do") or [])
            elif key == "if" and isinstance(cfg, dict):
                names |= _captured_vars(cfg.get("then") or []) | _captured_vars(cfg.get("else") or [])
    return names


def _one_line_condition(cond) -> str:
    """A screen condition as one line: ``element=Settings timeout_s=5``."""
    if not isinstance(cond, dict):
        return ""
    return " ".join(f"{k}={v}" for k, v in cond.items())


def load_use_target(target: str, source_path: str = "") -> FlowDef:
    """The flow a `use` step names: next to the including flow first, then by name."""
    sibling = Path(source_path).parent / target if source_path else None
    if sibling is not None and sibling.is_file():
        return parse_flow_file(sibling)
    return load_flow(target)


def _starts_with_launch(flow: FlowDef, depth: int = 0) -> bool:
    """True when the flow's first step is `launch`, or a `use` of such a flow.

    Such a piece starts its own app from any screen, so nothing is expected
    before its first step and a starts_on check would add nothing.
    """
    if depth > 8 or not flow.steps or not isinstance(flow.steps[0], dict):
        return False
    first = flow.steps[0]
    if "launch" in first:
        return True
    use = first.get("use")
    if isinstance(use, dict) and use.get("flow"):
        try:
            target = load_use_target(str(use["flow"]), flow.source_path)
        except Exception:
            return False
        return _starts_with_launch(target, depth + 1)
    return False


def flow_warnings(flow: FlowDef, check_uses: bool = True) -> list[str]:
    """Non-fatal problems with a flow: size, unset outputs, unchecked screens.

    Only the flow itself and its direct `use` targets are read. Nothing here
    touches a device, and a warning never fails a run or a validation.
    """
    name = flow.name or Path(flow.source_path or "flow").stem
    warnings: list[str] = []

    total = count_steps(flow.steps)
    limit = flow.max_steps if flow.max_steps is not None else config.FLOW_MAX_STEPS
    if total > limit:
        warnings.append(
            f"{name} has {total} steps (limit {limit}): consider splitting it into pieces "
            f"linked with use: (see FLOWS.md 'Pieces and suites'). To allow it, set "
            f"max_steps: {total} in the flow, or raise ANDROID_AUTOMATION_FLOW_MAX_STEPS.")

    assigned = set(flow.vars) | set(flow.inputs or {}) | _captured_vars(flow.steps)
    for out in flow.outputs:
        if out not in assigned:
            warnings.append(
                f"output '{out}' of {name} is never captured or set; callers get an "
                f"empty string for it")

    if check_uses:
        for target in dict.fromkeys(_uses_in(flow.steps)):
            try:
                used = load_use_target(target, flow.source_path)
            except Exception:
                continue  # a missing or broken target fails the run with its own error
            if used.starts_on is None and not _starts_with_launch(used):
                warnings.append(
                    f"used flow '{_stem(target)}' has no starts_on: nothing checks the "
                    f"screen it starts on (see FLOWS.md 'Pieces and suites')")
            if used.ends_on is None:
                warnings.append(
                    f"used flow '{_stem(target)}' has no ends_on: nothing checks the "
                    f"screen it leaves (see FLOWS.md 'Pieces and suites')")
    return warnings


def _index_entry(flow: FlowDef, path: Path, root: Path) -> dict:
    """One compact row of the flow index (parsed from the file, no device)."""
    description = flow.description.strip().splitlines()[0] if flow.description.strip() else ""
    uses = list(dict.fromkeys(_stem(t) for t in _uses_in(flow.steps)))
    top = [s for s in flow.steps if isinstance(s, dict)]
    entry = {
        "name": flow.name,
        "path": str(path.relative_to(root)),
        "description": description,
        "inputs": list(flow.inputs or {}),
        "outputs": list(flow.outputs),
        "starts_on": _one_line_condition(flow.starts_on),
        "ends_on": _one_line_condition(flow.ends_on),
        "uses": uses,
        "steps": count_steps(flow.steps),
        "suite": bool(top) and all("use" in s for s in top),
    }
    return {k: v for k, v in entry.items() if v not in ("", [], None, False, 0)}


def flow_index(folder: Path | None = None) -> tuple[list[dict], dict[str, list[str]]]:
    """The flow index for list_flows, and the names that more than one file uses.

    ``folder`` given: only that folder is indexed (recursively), and paths are
    relative to it. Otherwise the flow search dirs are indexed.
    Parses files only. A file that does not parse is left out.
    """
    entries: list[dict] = []
    first: dict[str, str] = {}
    duplicates: dict[str, list[str]] = {}
    for d in [folder] if folder is not None else flow_search_dirs():
        for yaml_file in sorted(d.rglob("*.yaml")):
            try:
                flow = parse_flow_file(yaml_file)
            except Exception:
                continue
            if flow.name in first:
                duplicates.setdefault(flow.name, [first[flow.name]]).append(str(yaml_file))
                continue
            first[flow.name] = str(yaml_file)
            entries.append(_index_entry(flow, yaml_file, d))
    return entries, duplicates


def discover_flows() -> list[dict]:
    """The flow index (see flow_index)."""
    return flow_index()[0]


def _find_in_tree(name: str, target: str) -> Path | None:
    """Name lookup under the single flows folder: subfolders included.

    ``<name>.yaml`` anywhere under the folder, or ``<name>/flow.yaml``. Two
    matches is an error that lists both paths.
    """
    hits: list[Path] = []
    for d in flow_search_dirs():
        hits += [p for p in sorted(d.rglob(name)) if p.is_file()]
        hits += [p for p in sorted(d.rglob("flow.yaml"))
                 if p.is_file() and p.parent.name == target]
    hits = list(dict.fromkeys(hits))
    if len(hits) > 1:
        raise ValueError(
            f"flow '{target}' is ambiguous under {config.FLOWS_DIR}: "
            + " and ".join(str(p) for p in hits))
    return hits[0] if hits else None


def _find_file(target: str) -> Path | None:
    """Resolve a flow path or bare name to a YAML file."""
    p = Path(target)
    if p.is_file():
        return p
    name = target if target.endswith(".yaml") else f"{target}.yaml"
    if config.FLOWS_DIR:
        return _find_in_tree(name, target)
    for d in flow_search_dirs():
        candidate = d / name
        if candidate.is_file():
            return candidate
        # allow subdirectory layout: <dir>/<name>/flow.yaml
        nested = d / target / "flow.yaml"
        if nested.is_file():
            return nested
    return None


def load_flow(target: str) -> FlowDef:
    """Load + validate a flow by path or name. Raises FileNotFoundError/ValueError."""
    f = _find_file(target)
    if f is None:
        searched = ", ".join(str(d) for d in flow_search_dirs())
        raise FileNotFoundError(
            f"Flow '{target}' not found (searched: {searched})")
    return parse_flow_file(f)


def save_flow(flow: FlowDef, target: str | None = None) -> str:
    """Serialize a FlowDef back to its source YAML (or ``target`` path)."""
    import yaml

    path = Path(target) if target else Path(flow.source_path)
    if not path:
        raise ValueError("save_flow requires a target path or flow.source_path")

    data = {
        "name": flow.name,
        "steps": flow.steps,
    }
    if flow.description:
        data["description"] = flow.description
    if flow.inputs:
        data["inputs"] = flow.inputs
    if flow.vars:
        data["vars"] = flow.vars
    if flow.on_error:
        data["on_error"] = flow.on_error

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return str(path)


def validate_flow_file(target: str) -> dict:
    """Validate a flow file or name. Returns {ok, errors, flow?}."""
    try:
        flow = load_flow(target)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    # load_flow -> parse_flow_file already validated (parse_flow raises on any
    # problem), so there is no second pass here.
    out = {"ok": True, "flow": flow.to_dict()}
    warnings = flow_warnings(flow)
    if warnings:
        out["warnings"] = warnings
    return out


# ---------------------------------------------------------------------------
# Scaffolding
# ---------------------------------------------------------------------------

FLOW_TEMPLATE = """\
name: {name}
description: "{goal}"

# inputs are enforced before the first step (missing required -> invalid_flow).
#   inputs:
#     code: string                                    # required
#     table: {{ type: number, default: 1 }}             # has a default -> optional
#     note: {{ type: string, required: false, default: "" }}   # optional (a default is required)
# Types: string | number | bool. Reference with ${{code}}.
inputs: {{}}
# vars: defaults (and captures) usable as ${{name}}. An undefined ${{name}} FAILS the
# step; write $${{ for a literal ${{.
vars: {{}}
# starts_on: the screen this flow expects before step 0, same syntax as wait_until.
#   It is checked once, without waiting: starts_on: {{ element: "Home" }}
# ends_on: the screen this flow leaves behind, waited for after the last step.
#   ends_on: {{ element: "Home", timeout_s: 10 }}
# outputs: vars handed back to the flow that calls this one with use (set by steps).
outputs: []

steps:
  # Semantic steps — labels, not coordinates.
  # Actions: tap, tap_any, set_text, scroll_to, press_key,
  #          wait_until, wait, capture, assert, screenshot, log,
  #          repeat, if, retry, use
  # Labels match the element's FULL text or content-desc exactly (case-sensitive).
  # For partial/pattern matches be explicit: "contains:Task" or "regex:^Task.*".
  # An unreadable screen fails the step; it never counts as "element absent".
  # Step-level keys go BESIDE the action, never inside its config:
  #   - tap: {{ label: "Maybe" }}
  #     optional: true        # also: self_heal, fallbacks, name, goal, hint
  - log: {{ message: "Starting {name}" }}
  - tap:
      label: "TODO: replace with a visible label"

on_error:
  - screenshot: {{ to: "failure.png" }}
  - log: {{ message: "Failed at ${{flow_error}}" }}
"""


def new_flow(name: str, goal: str = "", out_dir: str | None = None) -> dict:
    """Scaffold a new flow skeleton. Returns {path, name, message}."""
    import re
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    safe = safe.strip("_")
    if not safe:
        raise ValueError("invalid flow name")

    target_dir = Path(out_dir) if out_dir else USER_FLOWS
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{safe}.yaml"

    if path.exists():
        raise FileExistsError(f"Flow already exists: {path}")

    path.write_text(FLOW_TEMPLATE.format(name=safe, goal=goal or f"Flow {safe}"),
                    encoding="utf-8")
    return {"name": safe, "path": str(path),
            "message": f"Created flow skeleton at {path}"}
