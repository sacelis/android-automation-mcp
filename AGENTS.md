# AGENTS.md

Guidance for AI coding agents working on this repository (the `android-automation`
MCP server). For using the server, see [README.md](README.md). Human contributors
should read [CONTRIBUTING.md](CONTRIBUTING.md); everything there applies to you.

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[images]' pytest
python -m pytest -q                 # full suite, offline, about a minute
python -m pytest tests/test_x.py -q # one file
python -m android_automation        # run the server (stdio)
```

## Where things live

- Tool schemas, profiles and the dispatcher: `android_automation/server.py`.
- Tool handlers: `android_automation/tools.py` (large; search by `handle_<tool>`).
- Settings: `android_automation/config.py`. Device and lease logic: `device.py`,
  `session_scope.py`.
- Flow engine: `android_automation/flows/`. Recovery loop: `recovery.py`.
- Docs: `docs/` (tools, flows, devices, troubleshooting), `examples/`, `skills/`.
- Version: `android_automation/__init__.py`. History: `CHANGELOG.md`.

## Rules

- Do not touch a real device or emulator from tests or while editing. Tests use fakes.
- Do not print to stdout in server code; stdout is the MCP protocol channel.
- Keep tool results compact (see the payload section of [docs/TOOLS.md](docs/TOOLS.md)).
- Change behaviour only with a test. Keep documentation in step with the code: tool
  list, profiles, flow steps and settings are documented in `docs/` and the README.
  Verify claims against the code instead of copying them from older docs.
- Use neutral names in tests, docs and examples (`com.example.app`,
  `com.android.settings`). No credentials, private serials or machine-specific paths.
- A behaviour change bumps `__version__` and adds a `CHANGELOG.md` entry; do not edit old
  entries. Do not bump the version for documentation-only changes.
- Keep changes scoped to what was asked. Do not add features or refactors on the side.
- Commit messages: a short imperative summary, with the issue number when there is one.
