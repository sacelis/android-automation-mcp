"""Choose the flows a set of changed files affects (the CLI's change selection).

A flow covers what it runs: its own ``covers:`` globs and file, plus those of
every flow it reaches through ``use``. Parses files only, never touches a device.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .inputs import parse_input_specs
from .library import _starts_with_launch, _uses_in, load_use_target
from .models import FlowDef, is_suite


def glob_regex(pattern: str) -> re.Pattern:
    """A path glob as a regex: ``*`` and ``?`` stay inside a folder, ``**`` crosses them."""
    pattern = pattern.removeprefix("./")
    out: list[str] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        end = pattern.find("]", i + 2) if c == "[" else -1
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif end > 0:
            body = pattern[i + 1:end].replace("\\", "\\\\")
            out.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
            i = end
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z")


def _git(cwd: Path, *args: str) -> str:
    try:
        proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                              text=True, errors="surrogateescape", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"git failed: {exc}") from exc
    if proc.returncode != 0:
        raise ValueError(f"git {args[0]} failed: "
                         f"{proc.stderr.strip() or f'exit {proc.returncode}'}")
    return proc.stdout


def repo_root(cwd: Path) -> Path | None:
    try:
        return Path(_git(cwd, "rev-parse", "--show-toplevel").strip()).resolve()
    except ValueError:
        return None


def changed_since(root: Path, ref: str) -> list[str]:
    """Files that differ from the merge base with ``ref``: committed, not committed, new."""
    if ref.startswith("-"):
        raise ValueError(f"not a git ref: {ref}")
    try:
        base = _git(root, "merge-base", ref, "HEAD").strip()
    except ValueError as exc:
        raise ValueError(f"cannot compare with '{ref}': unknown ref, or no common commit "
                         f"(a shallow clone needs more history). {exc}") from exc
    out = _git(root, "diff", "--name-only", "--no-renames", "-z", base, "--")
    out += _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    return list(dict.fromkeys(p for p in out.split("\0") if p))


def repo_relative(path: str, root: Path) -> str:
    """A --changed-file value as git would print it."""
    p = Path(path)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(root).as_posix()
        except ValueError:
            return p.as_posix()
    return p.as_posix()


@dataclass
class Choice:
    flow: FlowDef
    path: Path
    selected: bool = True
    reason: str = ""
    # Flows reached through `use`, by resolved path.
    reached: dict = field(default_factory=dict)


def _reach(flow: FlowDef) -> tuple[dict, list[str]]:
    """Every flow ``flow`` reaches through `use`, and the targets that cannot be read."""
    found: dict[Path, FlowDef] = {}
    broken: list[str] = []
    todo = [flow]
    while todo:
        current = todo.pop(0)
        for target in _uses_in(current.steps) + _uses_in(current.on_error):
            if "${" in target:
                broken.append(target)
                continue
            try:
                used = load_use_target(target, current.source_path)
            except (OSError, ValueError):
                broken.append(target)
                continue
            key = Path(used.source_path).resolve()
            if key not in found:
                found[key] = used
                todo.append(used)
    return found, broken


def _always_runs(flow: FlowDef) -> set[Path]:
    """The flows ``flow`` runs every time: required top-level `use` steps, transitively."""
    found: set[Path] = set()
    todo = [flow]
    while todo:
        current = todo.pop()
        for step in current.steps:
            cfg = step.get("use")
            if not isinstance(cfg, dict) or step.get("optional"):
                continue
            try:
                used = load_use_target(str(cfg.get("flow")), current.source_path)
            except (OSError, ValueError):
                continue
            key = Path(used.source_path).resolve()
            if key not in found:
                found.add(key)
                todo.append(used)
    return found


def _starts_alone(flow: FlowDef, given: set[str]) -> bool:
    """False when the flow expects a screen it does not open, or an input nobody gave."""
    if flow.starts_on and not _starts_with_launch(flow):
        return False
    return not any(
        spec["required"] and not spec["has_default"]
        and name not in given and name not in flow.vars
        for name, spec in parse_input_specs(flow.inputs)[0].items())


def _why(choice: Choice, changed: list[str], root: Path) -> str:
    """Why these changes affect this flow, or "" when they do not."""
    flows = {choice.path: choice.flow, **choice.reached}
    files = {(root / c).resolve(): c for c in changed}
    for path, flow in flows.items():
        if path in files:
            which = "flow file" if path == choice.path else f"used flow '{flow.name}'"
            return f"{which} changed: {files[path]}"
    for path, flow in flows.items():
        for glob in flow.covers:
            rx = glob_regex(glob)
            hit = next((c for c in changed if rx.match(c)), None)
            if hit is not None:
                via = "" if path == choice.path else f" of used flow '{flow.name}'"
                return f"{hit} matches covers '{glob}'{via}"
    return ""


def select(flows: list[FlowDef], changed: list[str] | None, root: Path,
           run_all_on: list[str], given: set[str], drop_included: bool) -> list[Choice]:
    """One Choice per flow, in order.

    ``changed`` None: no change filter, everything is selected. ``given``: the
    names of the inputs supplied. ``drop_included``: a selected flow that another
    selected flow already runs is not run again.
    """
    choices: list[Choice] = []
    for flow in flows:
        choice = Choice(flow, Path(flow.source_path).resolve())
        choice.reached, broken = _reach(flow)
        choices.append(choice)
        if changed is None:
            continue
        everything = next(((c, g) for g in run_all_on for c in changed
                           if glob_regex(g).match(c)), None)
        if everything:
            choice.reason = f"{everything[0]} matches --run-all-on '{everything[1]}'"
        else:
            choice.reason = _why(choice, changed, root)
        if not choice.reason and broken and changed:
            # Unknown dependencies: running is the safe answer.
            choice.reason = f"uses '{broken[0]}', which cannot be checked for changes"
        if not choice.reason:
            choice.selected = False
            choice.reason = "not affected by the changes"

    if not drop_included:
        return choices
    selected = [c for c in choices if c.selected]
    included: dict[Path, str] = {}
    for outer in selected:
        always = _always_runs(outer.flow) if is_suite(outer.flow.steps) else set()
        for inner in selected:
            if inner.path == outer.path or inner.path not in outer.reached \
                    or outer.path in inner.reached:
                continue
            # A piece that cannot start on its own runs through whoever uses it.
            if inner.path in always or not _starts_alone(inner.flow, given):
                included.setdefault(inner.path, outer.flow.name)
    for choice in selected:
        if choice.path in included:
            choice.selected = False
            choice.reason = f"runs as part of '{included[choice.path]}'"
    return choices
