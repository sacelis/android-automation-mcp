# android-automation MCP

Drive Android devices from an AI agent without burning the context window.

An [MCP](https://modelcontextprotocol.io) server that drives Android devices over ADB (USB, Wi-Fi, or emulator), giving an agent tools to inspect the screen, tap, type, read logcat, install APKs, query app databases, and run repeatable YAML flows. Two things set it apart. Interaction tools return a compact diff of what changed instead of the whole view tree by default, and results are capped to protect the context window. Flows are small linked pieces (`use`, `starts_on`/`ends_on`, suites), and when a step fails the agent can apply a fix and resume from the failed step instead of restarting the run ([docs/FLOWS.md](docs/FLOWS.md)).

## Demo

Demo coming soon.

## Requirements

- **Python 3.11 or newer.**
- **`adb`** (Android platform-tools) on `PATH`. Set `ANDROID_HOME` (or
  `ANDROID_SDK_ROOT`) if you want `install_apk` to read package names with
  `aapt`/`aapt2`.
- **A device:** a USB device with USB debugging enabled, a device reachable over
  wireless debugging, or a running emulator. `adb devices` must list it as `device`.
- **Pillow (optional):** only for annotation overlays, long-screenshot stitching,
  pixel diff and visual reports.

## Install

```bash
git clone https://github.com/sacelis/android-automation-mcp.git
cd android-automation-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -e .            # or: pip install -e '.[images]' for the Pillow features
                            # '.[server]' adds the faster UI server backend
```

Check that it starts (it speaks MCP over stdio and waits for a client, so stop it
with Ctrl+C):

```bash
python -m android_automation
```

## Configure your MCP client

In every example, `command` must be the interpreter that has the package installed
(here the virtualenv from above). Replace `/path/to/android-automation-mcp` with your
checkout. `ANDROID_AUTOMATION_TOOL_PROFILE` and the other variables are optional; see
the [reference below](#configuration).

### Claude Code

```bash
claude mcp add-json android-automation '{
  "type": "stdio",
  "command": "/path/to/android-automation-mcp/.venv/bin/python",
  "args": ["-m", "android_automation"],
  "env": {"ANDROID_AUTOMATION_TOOL_PROFILE": "lean"}
}'
```

Add `--scope user` to make it available in every project.

### Claude Desktop

Edit `claude_desktop_config.json` (Settings, Developer, Edit Config) and restart the app:

```json
{
  "mcpServers": {
    "android-automation": {
      "command": "/path/to/android-automation-mcp/.venv/bin/python",
      "args": ["-m", "android_automation"],
      "env": {"ANDROID_AUTOMATION_TOOL_PROFILE": "lean"}
    }
  }
}
```

### Cursor

Put the same `mcpServers` block in `~/.cursor/mcp.json` (all projects) or
`.cursor/mcp.json` (one project):

```json
{
  "mcpServers": {
    "android-automation": {
      "command": "/path/to/android-automation-mcp/.venv/bin/python",
      "args": ["-m", "android_automation"],
      "env": {"ANDROID_AUTOMATION_TOOL_PROFILE": "lean"}
    }
  }
}
```

### opencode

In `opencode.json`. Note the key is `environment`, not `env`, and `command` is an array:

```json
{
  "mcp": {
    "android-automation": {
      "type": "local",
      "command": ["/path/to/android-automation-mcp/.venv/bin/python", "-m", "android_automation"],
      "environment": {"ANDROID_AUTOMATION_TOOL_PROFILE": "lean"},
      "enabled": true
    }
  }
}
```

### Other clients

Any client that launches a stdio MCP server works: use the command
`python -m android_automation` with the interpreter that has the package installed.
Several devices or several concurrent sessions are covered in
[docs/DEVICES.md](docs/DEVICES.md).

## First steps

Ask your agent, or call the tools yourself, in this order:

1. **`list_devices`** shows what ADB sees, with state and lease status. With several
   devices online, choose one with `select_device(serial)`, or pass `serial` on each
   call.
2. **`get_screen_description`** is the cheapest first look: title, tabs, labels,
   actions, dialogs. **`get_ui_tree`** gives the full hierarchy, and with
   `format="objects"` it returns JSON with `centerX`/`centerY` for each node.
3. **Act.** `tap_text("Settings")` taps by label. `set_text` types into a field.
   `act` runs several steps in one call:

   ```json
   {"steps": [{"tap_text": "Network & internet"}, {"tap_text": "Internet"}]}
   ```

   A tap by label already settles 0.8 s, so chain label steps directly. Add
   `wait_until` only for slow content (network, loading), as each poll costs a UI
   dump; coordinate taps do not settle. A missing label fails at once and returns the
   screen; put `self_heal: true` on a step to let it scroll for the label.

4. **Run a flow.** A flow is a YAML file you can commit and re-run. Check it without a
   device using `validate_flow`, then `run_flow`. Runnable examples for the stock Settings
   app are in [examples/](examples/README.md); the authoring guide is
   [docs/FLOWS.md](docs/FLOWS.md).

## Tools

42 tools in the default `full` profile, 27 in `lean`.

| Area | Tools |
|---|---|
| Discovery and devices | `get_capabilities`, `list_devices`, `select_device`, `unlock_emulator`, `discover_wireless_adb`, `get_device_info`, `get_current_activity` |
| Looking | `get_screen_description`, `get_ui_tree`, `get_window_info`, `screenshot`, `search_elements`, `wait_for_element`, `get_recovery_screenshot` |
| Interacting | `tap_text`, `tap_any`, `tap`, `tap_and_verify`, `long_press`, `swipe`, `scroll`, `scroll_to_text`, `scroll_to_end`, `set_text`, `press_key`, `input_pin`, `act` |
| Apps and device | `install_apk`, `app`, `emulator`, `device_power`, `run_as_sqlite3`, `adb_shell` |
| Logs and annotations | `search_logcat`, `clear_logcat`, `annotate`, `clear_annotations` |
| Flows | `run_flow`, `run_flow_with_recovery`, `list_flows`, `validate_flow`, `new_flow` |

The tool schema is re-sent on every request, so `ANDROID_AUTOMATION_TOOL_PROFILE=lean`
hides the flow, logcat, annotation and a few device tools from the advertised list (they
still dispatch by name). Descriptions, parameters, the exact lean list and the
payload-size controls are in [docs/TOOLS.md](docs/TOOLS.md).

Failures come back as `{code, message, remediation, context}` with codes such as
`NO_DEVICE`, `DEVICE_BUSY`, `SESSION_REQUIRED` and `ELEMENT_NOT_FOUND`.

## Command line and CI

The same flows run without an MCP client:

```bash
android-automation run smoke_suite --apk app-debug.apk --junit out/flows.xml
android-automation run --flows-dir flows --changed-since origin/main --list
```

The second form picks only the flows whose `covers:` globs (or files) a change
touches. Options and exit codes are in
[docs/FLOWS.md](docs/FLOWS.md#from-the-command-line-and-ci). With no arguments
`android-automation` starts the MCP server.

## Configuration

Settings are environment variables. The same names can also be set in a YAML file,
read from the first of `./.android-automation.yaml`,
`~/.config/android-automation.yaml` and `/etc/android-automation.yaml` that exists.
Environment variables win over the file.

```yaml
# .android-automation.yaml
ANDROID_AUTOMATION_TOOL_PROFILE: lean
SCREENSHOT_DIR: /tmp/screenshots
DEVICE_LEASE_TTL: 300
```

| Variable | Default | Purpose |
|---|---|---|
| `ANDROID_AUTOMATION_TOOL_PROFILE` | `full` | `full` or `lean` advertised tool surface. |
| `ANDROID_SERIAL` | auto-detect | Always target this device. Leave unset to auto-detect and use `select_device`. `EMULATOR_SERIAL` is an older alias. |
| `ANDROID_AUTOMATION_PIN_DEVICE` | unset | Hard-pin this server process to one serial (one server per device). |
| `ANDROID_AUTOMATION_UI_BACKEND` | `dump` | How the view tree is read: `dump` (`uiautomator dump`) or `server` (faster; needs the `server` extra and opens a port on the device). Read [docs/DEVICES.md](docs/DEVICES.md#ui-server-backend-optional) first. |
| `ADB_SERVER_HOST` / `ADB_SERVER_PORT` | `localhost` / `5037` | ADB server address. |
| `ANDROID_HOME` / `ANDROID_SDK_ROOT` | unset | SDK location, for `aapt`/`aapt2`. |
| `SCREENSHOT_DIR` | `/tmp/screenshots` | Where screenshots and the server log (`android_automation.log`) are written. |
| `ANDROID_AUTOMATION_MAX_PAYLOAD_BYTES` | `12000` | Cap on one text result; cut at a line boundary. `0` disables it. |
| `ANDROID_AUTOMATION_LOG_PAYLOADS` | off | `1` logs bytes and timing for every call. |
| `ANDROID_AUTOMATION_FLOWS_DIR` | unset | One folder for all flows: the only folder searched, with names found in any subfolder. See [docs/FLOWS.md](docs/FLOWS.md#13-pieces-and-suites). |
| `ANDROID_AUTOMATION_FLOW_MAX_STEPS` | `24` | Flows with more steps get a size warning (not an error). A flow can set its own `max_steps:`. |
| `DIFF_SNAPSHOT_TTL` | `8` | Seconds a UI snapshot may be reused as the "before" of a diff. `0` disables reuse. Environment only. |
| `FLOW_STEP_TIMEOUT_S` | `120` | Wall-clock budget per flow step, plus any wait the step declares. |
| `DEVICE_LEASES_DIR` | `<parent of SCREENSHOT_DIR>/.leases` | Directory for cross-process device lease files. Share it between processes that use the same devices. |
| `DEVICE_LEASE_TTL` | `300` | Seconds of inactivity before a lease can be reclaimed. |
| `DEVICE_QUEUE_WAIT` | `30` | Seconds a call waits in the queue for a busy device. |
| `ANDROID_AUTOMATION_SESSION_TTL` | `43200` | Seconds without a call before a client session loses its device selection. |
| `SCREEN_ON_TIMEOUT` | `300` | Screen timeout (seconds) applied while a physical device is in use. |
| `SWIPE_DURATION` | `100` | Duration in ms of the swipe used to wake or unlock the screen. |
| `EMULATOR_BOOT_TIMEOUT` | `180` | Seconds to wait for an emulator to finish booting. |
| `EMULATOR_START_DEADLINE` | `90` | Most seconds `emulator(action="start")` blocks; past it returns `booting` (confirm with `list_devices`). |
| `EMULATOR_AVD` | unset | AVD that `emulator(action="start")` boots when no `avd` is given. Unset with one AVD defined: that one is used. |
| `EMULATOR_EXTRA_ARGS` | unset | Extra flags for the SDK `emulator` binary on every start, e.g. `-no-snapshot`. |
| `EMULATOR_API_URL` | unset | Optional HTTP service for `emulator(action="start"/"stop")`. Unset: the local SDK emulator is used. See [docs/DEVICES.md](docs/DEVICES.md#starting-an-emulator). |

## Documentation

- [docs/TOOLS.md](docs/TOOLS.md): every tool, profiles, payload budget, error codes.
- [docs/FLOWS.md](docs/FLOWS.md): writing, validating and running flows, and running towards a goal with `goal` and `hint` on steps ([section 9a](docs/FLOWS.md#9a-running-towards-a-goal)).
- [docs/FLOW_REFERENCE.md](docs/FLOW_REFERENCE.md): step vocabulary, label matching, results, recovery.
- [docs/DEVICES.md](docs/DEVICES.md): device selection, several sessions, leases, pinned servers.
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): common problems.
- [examples/](examples/README.md): runnable example flows.
- [skills/android_automation.md](skills/android_automation.md): a short guide you can give an AI agent that uses this server.
- [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md): working on this repository.
- [CHANGELOG.md](CHANGELOG.md): version history.

## License

MIT. See [LICENSE](LICENSE).

---

<p align="center"><sub>Made with effort and a lot of tokens from Colombia</sub></p>
