# Tools

Everything the server advertises, how the two tool profiles differ, and how it
keeps results small. Parameter names below match the schemas the server sends;
ask your client to show a tool's schema for the complete list. Every tool also
takes an optional `serial` argument that routes that one call to a specific
device (see [DEVICES.md](DEVICES.md)).

## Recommended loop

1. `get_screen_description` (cheap summary) or `get_ui_tree` (full tree).
2. Act with `tap_text`, `tap`, `set_text`, `scroll`, `press_key`, or several steps
   at once with `act`.
3. Read the UI diff the action returned. Every interaction tool appends a compact
   diff (added, removed and modified nodes, dialog and activity transitions, and
   whether it is a `new screen` or an `update`)
   by default, so a follow-up tree read is rarely needed. Pass `diff: false` to get
   only a one-line result. On a `new screen` the node lists are left out: the diff
   carries the whole screen description instead, plus the screen, activity and
   dialog lines and the element counts. A dialog that fills the new screen also
   lists its named elements (up to 30). An `update` keeps the added, removed and
   modified lists.

Take a `screenshot` only when you need pixels (WebViews, canvases, games); the
tree and the description are cheaper and more precise. The server only controls the
device. It does not interpret images.

## All tools (full profile, 42)

### Discovery and devices

| Tool | What it does |
|---|---|
| `get_capabilities` | Server version, connected devices, supported features, routing rules. |
| `list_devices` | Every ADB device with type, model, state and lease status. Marks the device this session targets. |
| `select_device` | Make a serial this session's default. Acquires its lease; waits up to about 30 s in a FIFO queue if another process holds it. |
| `unlock_emulator` | Force-release the lease on the target device (for example after a crashed session). |
| `discover_wireless_adb` | Find and connect a phone's wireless-debugging port by IP (mDNS, then port scan). |
| `get_device_info` | Model, SDK level, resolution, density. |
| `get_current_activity` | The focused activity. |

### Looking at the screen

| Tool | What it does |
|---|---|
| `get_screen_description` | Markdown summary: title, tabs, labels, actions, toggles with state, dialogs. The cheapest first look. |
| `get_ui_tree` | The UI hierarchy. `format`: `markdown` (default), `summary`, `xml`, `objects` (structured JSON with `centerX`/`centerY`). `extended=true` scrolls through all scrollable content and returns one merged tree. |
| `get_window_info` | The window stack: dialogs, keyboard, dimmed layers, z-order. |
| `screenshot` | PNG, with pending annotations burned in. `scale=0.5` is enough for layout checks. |
| `get_recovery_screenshot` | Last-resort visual check. Optional `include_ui_tree`. |
| `search_elements` | Find elements matching all given criteria (`text`, `id`, `content_desc`, `class_type`, `clickable`, `enabled`). Compact lines, `limit=10`, `detail=true` for full records, `click=true` to tap a single match. `id` is a resource-id lookup. |
| `wait_for_element` | Poll until an element appears (`id`, `text` or `content_desc`, `timeout_ms`). |

### Interacting

| Tool | What it does |
|---|---|
| `tap_text` | Tap an element by label; resolves the clickable ancestor. Errors on ambiguity. |
| `tap_any` | Tap the first of several `labels` that resolves uniquely. |
| `tap` | Tap `(x, y)`. |
| `tap_and_verify` | Tap, wait, then check expectations (`dialog`, `element`, `element_not`, `activity`). |
| `long_press` | Long-press `(x, y)` for `duration_ms`. |
| `swipe` | Swipe `(x1, y1)` to `(x2, y2)`. |
| `scroll` | Semantic scroll inside a container (`direction`, `container`, `percentage`, `speed`, `anchor`). Prefer it over `swipe`. |
| `scroll_to_text` | Scroll until a label is visible; optionally tap it. |
| `scroll_to_end` | Scroll to the end of a list and return the last visible rows. |
| `set_text` | Clear the field, type, dismiss the keyboard. `label=` focuses that field first. ASCII only. |
| `press_key` | A key by name (`BACK`, `HOME`, `ENTER`, `DELETE`, `TAB`, `SPACE`, `DPAD_*`, `VOLUME_*`, `POWER`, `MENU`) or by numeric keycode. |
| `input_pin` | Tap a numeric PIN on a 3x4 numpad. |
| `act` | Run an inline step list in one call; one line per step plus the screen afterwards. Takes the flow steps, including `open_link` (deeplinks) and `assert_log`. A missing label fails at once (`self_heal: true` on a step scrolls for it; `assert` keeps one short retry); a failed step returns the screen even with `return_screen: none`. See [FLOWS.md](FLOWS.md). |

`tap_text`, `tap_any`, `set_text` and `scroll_to_text` take an optional `index` to
choose one of several matches: `"first"`, `"last"`, or a 1-based number (`-1` is the
last, `-2` the second to last). Order is top to bottom, then left to right, and the
index counts the same matches that make a label ambiguous. Out of range fails and
reports the count; it never picks another element. Without `index`, an ambiguous
label still fails. See [FLOW_REFERENCE.md](FLOW_REFERENCE.md#choosing-one-of-several-matches-index).

### Apps and device state

| Tool | What it does |
|---|---|
| `install_apk` | Install an APK, wake the device, launch the app and wait until it is in the foreground. Returns the activity. Reports `package_unresolved` or `uninstall_error` instead of silently doing nothing. `wipe_data` and `force_reinstall` need an explicit device when several sessions share the server. |
| `app` | `action`: `launch`, `stop` (force-stop) or `clear_data` for a `package_name`. `launch` counts as up when the top task's base activity belongs to the package, even if another package's screen is in front. |
| `emulator` | `action`: `setup`, `start` (`avd`), `stop` (`serial`), `list`, `dismiss_dialogs`, `disable_animations`. See the note below. |
| `device_power` | `action`: `wake`, `sleep`, `shutdown`, `status`, `keep_awake`, `restore_timeout`, `dim`, `restore_brightness`. `status` reports battery, screen, Wi-Fi, ADB health and per-session payload totals. |
| `run_as_sqlite3` | Run SQL or dot-commands on an app database through `run-as <package> sqlite3` (debuggable apps only). |
| `adb_shell` | Escape hatch: a raw `adb shell` command. Requires a `reason`. Use it only when no other tool covers the need. |

`emulator(action="start", avd=<name>)` boots an AVD with the Android SDK on this
machine and returns its serial once it has booted. The AVD defaults to
`EMULATOR_AVD`, or to the only AVD defined. `emulator(action="list")` lists the
AVDs. `start` returns `status` `booted`, `booting` (confirm with `list_devices`) or
`failed`; it never blocks past `EMULATOR_START_DEADLINE`. `emulator(action="stop", serial=<serial>)` stops one with `adb emu kill`.
Set `EMULATOR_API_URL` only if you run your own HTTP service for start and stop.
See [DEVICES.md](DEVICES.md#starting-an-emulator). `setup`, `dismiss_dialogs` and
`disable_animations` work on any connected device.

### Logs and annotations

| Tool | What it does |
|---|---|
| `search_logcat` | Filter logcat by `package` (resolved to a PID), `level` (V/D/I/W/E/F), `tag` or `keyword`. `lines` defaults to 50 (max 2000). `clear_first` to see only new lines. |
| `clear_logcat` | Clear the log buffer, so the next capture shows only what happens next. |
| `annotate` | `kind`: `toast`, `box`, `arrow` or `list`. Markers are burned into later screenshots. |
| `clear_annotations` | Remove all pending annotations. |

### Flows

| Tool | What it does |
|---|---|
| `run_flow` | Run a YAML flow by name or path, with `inputs`. Per-step report. |
| `run_flow_with_recovery` | Run a flow with a recovery loop for failed steps. |
| `list_flows` | The flow index: name, path, description, inputs, outputs, `starts_on`/`ends_on`, `uses`, step count and `suite` for every flow in the search directories. Optional `dir` indexes only that folder (recursive; paths relative to it). Reads files only, no device. |
| `validate_flow` | Parse and schema-check a flow without touching a device. |
| `new_flow` | Scaffold a flow file with `starts_on`, `ends_on` and `outputs` placeholders. |

Flow tools are described in [FLOWS.md](FLOWS.md) and
[FLOW_REFERENCE.md](FLOW_REFERENCE.md).

## Tool profiles

The tool schema is re-sent on every request, so a session that only drives a UI
does not need the flow engine, logcat and annotation tools.
`ANDROID_AUTOMATION_TOOL_PROFILE` picks the advertised surface:

| Profile | Tools | Schema size |
|---|---|---|
| `full` (default) | 42 | about 33 KB |
| `lean` | 27 | about 21 KB |

`lean` advertises: `get_screen_description`, `get_ui_tree`, `get_window_info`,
`screenshot`, `search_elements`, `wait_for_element`, `get_current_activity`,
`act`, `tap`, `tap_text`, `tap_any`, `tap_and_verify`, `set_text`, `press_key`,
`input_pin`, `swipe`, `scroll`, `scroll_to_text`, `scroll_to_end`, `long_press`,
`device_power`, `emulator`, `app`, `install_apk`, `list_devices`,
`select_device` and `unlock_emulator`.

A profile only hides schemas. Every hidden tool still dispatches by name, so
callers that already know a tool name (and flows, which run steps in-process)
keep working. The environment variable works with every client. Some clients
(opencode, for instance) also let you disable individual tools per agent; tools
are exposed as `<server-name>_<tool>`, for example `android-automation_run_flow`.

## Screen reads

Tools that read the screen use `uiautomator dump`, or the optional uiautomator2
server with `ANDROID_AUTOMATION_UI_BACKEND=server`
([DEVICES.md](DEVICES.md#ui-server-backend-optional)). Results have the same
format with both. The server can leave out a few off-screen or status bar nodes,
so element totals and tree node ids can differ.

## Payload budget

Every tool result lands in the conversation and is re-sent on each later turn,
so size is a recurring cost. Three mechanisms keep it down:

- **Compact JSON.** Results use `separators=(",", ":")`, with no indentation.
- **Transport cap.** A text result above `ANDROID_AUTOMATION_MAX_PAYLOAD_BYTES`
  (default 12000) is cut at a line boundary and ends with
  `... truncated N of M bytes (limit L B). Re-run <tool> with ... to see the rest.`
  Truncation is always logged. `0` disables the cap.
- **Accounting.** With `ANDROID_AUTOMATION_LOG_PAYLOADS=1` each call logs
  `payload tool=<name> bytes=<n> truncated=<bool> elapsed_ms=<n>`. The counters are
  collected regardless, and `device_power(action="status")` reports
  `payload: {calls, total_bytes, truncated_calls, top}`.

Per-tool knobs let you ask for less: `search_elements(limit=10, detail=false)`,
`search_logcat(lines=50)`, `get_ui_tree(format="summary")`, `screenshot(scale=0.5)`.

### UI diffs and the snapshot cache

A diff needs a before and an after snapshot, and one `uiautomator dump` can take
a couple of seconds on a mid-range device. The before-state is almost always the
tree the previous action already produced, so the last snapshot is reused while
it is fresh:

- `DIFF_SNAPSHOT_TTL` seconds (default 8) is the reuse window. `0` disables reuse.
- Pass `diff_fresh: true` to an interaction tool if the screen may have changed
  on its own (the app navigated, an animation finished late, a notification arrived).
- Every interaction invalidates the cache, so the "after" of one action is the
  "before" of the next, and never older than the TTL.
- `tap_text` and `tap_any` use the tree they just dumped to find the label as the
  "before", which is newer than any cached one: two dumps per call.
- `scroll` shares its trees with the diff: two dumps cold, one when the cache is
  warm. With `container` and a warm cache it dumps a fresh pre-swipe tree (two
  dumps), so a stale tree cannot distort `contentMoved` or `canScrollMore`.

## Text entry

`set_text` never changes the device's input method. It lets the keyboard open,
clears the field, types, verifies the keyboard is up, and dismisses it with
`KEYCODE_BACK` (the focused IME swallows the first BACK and only hides the
keyboard, so dialogs and activities are not dismissed). On gesture-navigation
devices a back swipe would close dialogs, so it is only a fallback. If the
keyboard lingers, call `get_window_info` and check `imeVisible`. Text is ASCII
only; accented characters are stripped. In flows, a mismatch after typing fails
the step (see [FLOWS.md](FLOWS.md)). Leftover old text is checked in the same
read-back; when it cannot be ruled out, the field is cleared and typed again.

## Logcat patterns

```text
# Errors from one app after an action
clear_logcat()
...perform the action...
search_logcat(package="com.example.app", level="E", lines=50)

# A specific crash
search_logcat(tag="AndroidRuntime", keyword="FATAL", lines=20)
```

## Error codes

Failures return a machine-readable object:

```json
{
  "code": "SESSION_REQUIRED",
  "message": "Implicit device not allowed for install_apk force_reinstall",
  "remediation": "Pass serial= on the call, or call select_device() first if using a session, or set ANDROID_SERIAL",
  "context": {"action": "install_apk force_reinstall"}
}
```

Common codes: `NO_DEVICE`, `DEVICE_BUSY`, `DEVICE_OFFLINE`, `SESSION_REQUIRED`,
`PINNED_MISMATCH`, `DEVICE_UNAUTHORIZED`, `ELEMENT_NOT_FOUND`, `INSTALL_FAILED`,
`TIMEOUT`, `ADB_ERROR`. The authoritative list is `android_automation/errors.py`.
