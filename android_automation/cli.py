"""Command line entry: the MCP server with no arguments, ``run`` for headless flows.

``run`` uses the same flow resolution, install logic and engine as the MCP tools,
with no recovery: a failed step fails the flow. Input values are masked in
everything it prints or writes to the JUnit report.

Exit codes: 0 passed (or nothing selected), 1 a flow failed, 2 usage or setup error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from . import __version__, config
from . import device as dev

EXIT_OK, EXIT_FAILED, EXIT_SETUP = 0, 1, 2

USAGE = """usage: android-automation                 start the MCP server (stdio)
       android-automation run [options] [FLOW ...]   run flows headless
       android-automation run --help
       android-automation --version"""


class SetupError(Exception):
    """The run cannot start: bad arguments, flows, inputs, APK or device."""


def serve() -> None:
    """The MCP stdio server."""
    import asyncio

    from .server import _log, main as server_main

    try:
        asyncio.run(server_main())
    except BaseException as exc:  # record why we died, then re-raise unchanged
        _log("ERROR", f"MCP server exiting: {type(exc).__name__}: {exc}")
        raise


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        serve()
        return EXIT_OK
    if argv[0] == "run":
        args = _parser().parse_intermixed_args(argv[1:])
        flows_dir = config.FLOWS_DIR
        try:
            return _run(args)
        except SetupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_SETUP
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return EXIT_SETUP
        finally:
            config.FLOWS_DIR = flows_dir
    if argv[0] in ("-h", "--help"):
        print(USAGE)
        return EXIT_OK
    if argv[0] == "--version":
        print(__version__)
        return EXIT_OK
    print(USAGE, file=sys.stderr)
    return EXIT_SETUP


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="android-automation run",
        description="Run flows or suites on a device, without an MCP client.",
        epilog="Exit codes: 0 passed or nothing selected, 1 a flow failed, "
               "2 usage or setup error.",
        allow_abbrev=False)
    p.add_argument("flows", nargs="*", metavar="FLOW",
                   help="flow or suite, by name or path (default: every flow in the flows dir)")
    p.add_argument("--flows-dir", metavar="DIR",
                   help="the flows folder (default: ANDROID_AUTOMATION_FLOWS_DIR; "
                        "with no FLOW also ./flows)")
    p.add_argument("--apk", metavar="FILE", help="install this APK first (app data is kept)")
    p.add_argument("--serial", help="device (default: ANDROID_SERIAL, else the only device)")
    p.add_argument("--input", action="append", default=[], metavar="KEY=VALUE",
                   help="flow input (repeatable)")
    p.add_argument("--input-env", action="append", default=[], metavar="KEY=ENVVAR",
                   help="flow input read from an environment variable (repeatable)")
    p.add_argument("--artifacts", metavar="DIR", help="where screenshots are written")
    p.add_argument("--junit", metavar="FILE", help="write a JUnit XML report")
    p.add_argument("--changed-since", metavar="REF",
                   help="run only flows affected by changes since this git ref")
    p.add_argument("--changed-file", action="append", default=[], metavar="PATH",
                   help="run only flows affected by this changed file (repeatable)")
    p.add_argument("--run-all-on", action="append", default=[], metavar="GLOB",
                   help="a changed file matching this selects every flow (repeatable)")
    p.add_argument("--list", action="store_true",
                   help="print the selection and why; no device is used")
    return p


# ── Setup ────────────────────────────────────────────────────────────────


def _inputs(args) -> dict:
    values: dict[str, str] = {}
    for item in args.input:
        key, sep, value = item.partition("=")
        if not sep or not key:  # never echo the argument: it may be a value
            raise SetupError("--input must be KEY=VALUE")
        values[key] = value
    for item in args.input_env:
        key, sep, var = item.partition("=")
        if not sep or not key or not var:
            raise SetupError("--input-env must be KEY=ENVVAR")
        if var not in os.environ:
            # Only echo what looks like a variable name, not a pasted value.
            name = var if re.fullmatch(r"[A-Z_][A-Z0-9_]*", var) else "named"
            raise SetupError(f"--input-env {key}: environment variable {name} is not set")
        values[key] = os.environ[var]
    return values


def _candidates(args) -> list:
    """The flows the command names, or every flow in the flows folder."""
    from .flows.library import load_flow
    from .flows.parser import parse_flow_file

    if args.flows_dir:
        if not Path(args.flows_dir).expanduser().is_dir():
            raise SetupError(f"--flows-dir is not a directory: {args.flows_dir}")
        config.FLOWS_DIR = args.flows_dir
    flows = []
    try:
        if args.flows:
            flows = [load_flow(target) for target in args.flows]
        else:
            folder = Path(config.FLOWS_DIR or "flows").expanduser()
            if not folder.is_dir():
                raise SetupError(f"no flows folder at '{folder}': name a flow or "
                                 f"pass --flows-dir")
            for path in sorted(folder.rglob("*.yaml")):
                flows.append(parse_flow_file(path))
            if not flows:
                raise SetupError(f"no flows in '{folder}'")
    except (OSError, ValueError) as exc:
        raise SetupError(str(exc)) from exc
    unique = {Path(f.source_path).resolve(): f for f in flows}
    return list(unique.values())


def _choose(args, flows: list) -> list:
    from .flows import selection

    cwd = Path.cwd().resolve()
    root = selection.repo_root(cwd)
    changed = None
    if args.changed_since or args.changed_file:
        changed = []
        if args.changed_since:
            if root is None:
                raise SetupError("--changed-since needs a git repository")
            try:
                changed = selection.changed_since(root, args.changed_since)
            except ValueError as exc:
                raise SetupError(str(exc)) from exc
        changed += [selection.repo_relative(p, root or cwd) for p in args.changed_file]
    given = {item.partition("=")[0] for item in args.input + args.input_env}
    return selection.select(
        flows, changed, root or cwd, args.run_all_on, given,
        drop_included=changed is not None or not args.flows)


def _connect(args) -> None:
    """Route every device call of this process to one device and check it answers."""
    try:
        serial = (args.serial or config.PINNED_SERIAL or config.DEVICE_SERIAL
                  or dev.auto_detect_serial())
        dev.set_route_serial(serial)
        dev.get_device()
    except Exception as exc:
        raise SetupError(f"device: {exc}") from exc


def _install(apk: str) -> None:
    from .tools import handle_install_apk

    text = handle_install_apk(
        {"apk_path": apk, "launch": False, "force_reinstall": False})[0].text
    try:
        data = json.loads(text)
    except ValueError:
        raise SetupError(text) from None
    if not data.get("installed_ok"):
        raise SetupError(f"install failed: {data.get('error', 'unknown error')}. "
                         f"{data.get('hint', '')}".strip())
    print(f"installed {apk}", flush=True)


# ── Run and report ───────────────────────────────────────────────────────


def _masker(values):
    """Hide input values (3+ characters) in any text that leaves the process."""
    secrets: set[str] = set()
    for value in values:
        value = str(value)
        if len(value) >= 3:
            secrets |= {value, repr(value)[1:-1], value.replace(" ", "%s")}
    ordered = sorted(secrets, key=len, reverse=True)

    def mask(text) -> str:
        text = str(text)
        for secret in ordered:
            text = text.replace(secret, "***")
        return text

    return mask


def _run_one(choice, inputs: dict, artifacts: Path | None, mask) -> dict:
    """Run one flow; return the report row."""
    from .flows import run_flow

    name = choice.flow.name
    try:
        result = run_flow(choice.flow, inputs=inputs, artifacts_dir=artifacts, validated=True)
    except Exception as exc:
        return {"name": name, "path": choice.path, "status": "error", "time": 0.0,
                "cause": mask(f"{type(exc).__name__}: {exc}"), "where": "", "pieces": []}
    failure = result.failure or {}
    return {
        "name": name, "path": choice.path, "status": result.status, "time": result.elapsed_s,
        "cause": "" if result.ok else mask(result.error or result.status),
        "where": mask(failure.get("path", "")),
        "pieces": [mask(f"{p['name']}: {p['status']}") for p in result.pieces or []],
    }


def _xml_safe(text: str) -> str:
    return re.sub(r"[^\t\n\r\x20-퟿-�\U00010000-\U0010ffff]", "?", text)


def _write_junit(path: str, rows: list[dict]) -> None:
    errors = sum(1 for r in rows if r["status"] == "error")
    failures = sum(1 for r in rows if r["cause"]) - errors
    suite = ET.Element("testsuite", name="android-automation", tests=str(len(rows)),
                       failures=str(failures), errors=str(errors), skipped="0",
                       time=f"{sum(r['time'] for r in rows):.3f}")
    for row in rows:
        case = ET.SubElement(suite, "testcase", name=_xml_safe(row["name"]),
                             classname=_xml_safe(_display(row["path"])),
                             time=f"{row['time']:.3f}")
        if row["cause"]:
            tag = "error" if row["status"] == "error" else "failure"
            node = ET.SubElement(case, tag, message=_xml_safe(row["cause"]))
            node.text = _xml_safe(f"{row['where']}: {row['cause']}" if row["where"]
                                  else row["cause"])
        if row["pieces"]:
            ET.SubElement(case, "system-out").text = _xml_safe("\n".join(row["pieces"]))
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(suite).write(target, encoding="utf-8", xml_declaration=True)


def _display(path: Path) -> str:
    try:
        return path.relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _run(args) -> int:
    from .flows.inputs import bind_inputs

    flows = _candidates(args)
    inputs = {} if args.list else _inputs(args)  # --list needs no values
    choices = _choose(args, flows)
    selected = [c for c in choices if c.selected]

    print(f"selected {len(selected)} of {len(choices)} flow(s)")
    for c in choices:
        reason = c.reason or ("given" if args.flows else "in the flows folder")
        print(f"  {'run ' if c.selected else 'skip'}  {c.flow.name}  "
              f"{_display(c.path)}  ({reason})")
    sys.stdout.flush()
    if args.list:
        return EXIT_OK

    mask = _masker(inputs.values())
    if not selected:
        print("nothing to run: no flow is affected by the changes")
        if args.junit:
            _write_junit(args.junit, [])
        return EXIT_OK

    # Fail on a bad or missing input before the device is touched.
    for c in selected:
        problems = bind_inputs(c.flow.inputs, inputs, c.flow.vars)[1]
        if problems:
            raise SetupError(mask(f"{c.flow.name}: {'; '.join(problems)}"))
    if args.apk and not Path(args.apk).is_file():
        raise SetupError(f"APK not found: {args.apk}")

    rows: list[dict] = []
    with dev.run_lease_scope():
        _connect(args)
        try:
            dev.ensure_screen_awake()
        except Exception:
            pass  # best effort, as for MCP calls
        if args.apk:
            _install(args.apk)
        folders: set[str] = set()
        for c in selected:
            artifacts = None
            if args.artifacts:
                base = re.sub(r"[^A-Za-z0-9_.-]", "_", c.flow.name).strip(".") or "flow"
                folder, n = base, 1
                while folder in folders:
                    n += 1
                    folder = f"{base}_{n}"
                folders.add(folder)
                artifacts = Path(args.artifacts) / folder
            row = _run_one(c, inputs, artifacts, mask)
            rows.append(row)
            print(f"{'FAIL' if row['cause'] else 'PASS'}  {row['name']}  "
                  f"({row['status']}, {row['time']:.1f}s)")
            if row["cause"]:
                print(f"      {row['where'] + ': ' if row['where'] else ''}{row['cause']}")
            for piece in row["pieces"]:
                print(f"      - {piece}")
            sys.stdout.flush()

    failed = sum(1 for r in rows if r["cause"])
    print(f"{len(rows) - failed} passed, {failed} failed")
    if args.junit:
        _write_junit(args.junit, rows)
    return EXIT_FAILED if failed else EXIT_OK
