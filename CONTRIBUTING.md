# Contributing

Thanks for helping out. This is a small Python project; the workflow below keeps
changes easy to review.

## Development setup

You need Python 3.11 or newer. No device or emulator is needed to run the tests.

```bash
git clone https://github.com/sacelis/android-automation-mcp.git
cd android-automation-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[images]' pytest
python -m pytest -q
```

Run one file or test with `python -m pytest tests/test_flow_patch.py -q` or
`-k name`. A source checkout can also be run directly: `python -m android_automation`.

## Layout

| Path | Purpose |
|---|---|
| `android_automation/server.py` | MCP server setup, tool schemas, the tool profiles, the dispatcher (`call_tool`), stdout guard |
| `android_automation/tools.py` | Tool handler functions and the handler registry |
| `android_automation/config.py` | Environment and config-file settings, key codes, timeouts |
| `android_automation/device.py` | ADB client, device resolution, leases, power and wake |
| `android_automation/session_scope.py` | Per-client-session device selection |
| `android_automation/errors.py`, `device_errors.py` | Structured error codes, device-loss classification |
| `android_automation/view_tree.py`, `elements.py`, `window.py`, `analysis.py` | UI dump parsing, element search, window stack, scrolling analysis |
| `android_automation/resolver.py`, `text_entry.py` | Label matching and `set_text` |
| `android_automation/ui_diff.py`, `payload.py`, `models.py` | UI diffs, payload cap and accounting, result models |
| `android_automation/screenshot.py`, `pil_compat.py` | Screenshots and annotations (Pillow is optional) |
| `android_automation/recovery.py` | The flow recovery loop and its run registry |
| `android_automation/flows/` | The flow engine: parser, models, actions, assertions, engine, library, `patch.py` |
| `tests/` | The test suite |
| `docs/`, `examples/`, `skills/` | Documentation, example flows, the agent quick reference |

## Tests

- The suite runs offline. Behaviour that needs a device (taps, tree dumps, leases,
  device loss) is tested against fakes: stand-in devices and canned `uiautomator`
  XML, monkeypatched ADB calls, and temporary lease directories.
  `tests/conftest.py` redirects the log file and resets per-session state for every test.
- Test files are named for the behaviour they cover (`test_flow_outcomes.py`,
  `test_multi_device_routing.py`, `test_tool_profile.py`). Add to the closest one, or
  start a new file for a new area.
- Fix a bug with a regression test that fails before the fix.
- Do not make a test depend on a real device or emulator. Use neutral fixtures such
  as the package `com.example.app` and generic screen text.
- Flow documentation is checked too: every complete YAML flow in `docs/` and
  `examples/` should pass `validate_flow` (see the end of [docs/FLOWS.md](docs/FLOWS.md)).

If you change a flow or device behaviour that tests cannot reach, say in the pull
request what you ran it on (device or emulator model, Android version).

## Conventions

- Keep tool output small. Results become permanent context for the agent. Prefer
  compact lines, honour the payload cap, and add a knob (`limit`, `detail`) rather
  than returning everything.
- Never write to stdout from the server process. It is the protocol channel.
  Use `device.log()`, which writes to stderr and the log file.
- A new tool needs a schema in `server.py`, a handler registered in `tools.py`, a
  decision on whether it belongs in the `lean` profile, and a row in
  [docs/TOOLS.md](docs/TOOLS.md). The tests in `tests/test_tool_surface.py` and
  `tests/test_tool_profile.py` pin the advertised tool list.
- Never commit credentials, serial numbers of private devices, local paths or other
  machine-specific values. Use placeholders in docs and fixtures.
- Errors should be machine-readable (`errors.py` codes with remediation).

## Version and changelog

The version lives in one place: `__version__` in `android_automation/__init__.py`
(`pyproject.toml` reads it dynamically). Bump it in the pull request that changes
behaviour, following semantic versioning: a breaking change is a major bump, a new
feature or tool is minor, a fix or chore is patch. Documentation-only changes need no
bump.

Add an entry at the top of [CHANGELOG.md](CHANGELOG.md) under
`## <version> (<date>)`, in the style of the existing entries, with the issue number
where there is one. Do not rewrite old entries.

## Pull requests

1. Open or find an issue first for anything beyond a small fix.
2. Branch from `main`, named for the issue (`NN-short-slug`).
3. Keep the change focused. Do not mix refactors with behaviour changes.
4. Run the full suite, and put the command and result in the pull request
   (`.github/pull_request_template.md` has the checklist).
5. Update the docs touched by your change (tools, flow steps, settings).
6. Reference the issue (`Fixes #NN`).

Optionally, `scripts/pre-push.sh` is a git hook that refuses direct pushes to `main`:
`ln -sf ../../scripts/pre-push.sh .git/hooks/pre-push`.
