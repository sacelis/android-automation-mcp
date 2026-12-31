# android-automation MCP: agent quick reference

A short guide for an AI agent that has this server's tools. Server name:
`android-automation`. Full documentation is in [docs/](../docs/TOOLS.md).

## Which tool first

| Goal | Call | Then |
|---|---|---|
| See what is on screen | `get_screen_description()` | `tap_text()` or `search_elements()` |
| Tap something visible | `tap_text(label="Wi-Fi")` | read the diff it returns |
| Find an element and its coordinates | `search_elements(text="...")` | `tap(x, y)` |
| Find by resource-id | `search_elements(id="com.example.app:id/foo")` | |
| Coordinates for everything | `get_ui_tree(format="objects")` | use `centerX` / `centerY` |
| Type into a field | `set_text(text="...", label="Field label")` | |
| Run a known sequence | `act(steps=[...])` | one call, one line per step; a missing label fails at once (`self_heal: true` on a step scrolls); chain label steps without `wait`; `wait_until` only for slow content (each poll costs a dump) |
| Run a saved flow | `run_flow(path_or_name="name", inputs={...})` | branch on `ok` |
| Find flows to reuse | `list_flows()` | the index: inputs, outputs, `starts_on`/`ends_on`, `uses`, `suite` |
| Errors after an action | `clear_logcat()`, act, `search_logcat(level="E")` | |
| Query an app database | `run_as_sqlite3(package_name, database, query)` | debuggable apps only |
| Install an APK | `install_apk(apk_path=...)` | returns the foreground activity |

## UI tree formats

`get_ui_tree(format=...)`: `markdown` (default, readable), `summary` (scroll
containers, dialogs, clipping), `objects` (JSON with bounds and `centerX`/`centerY`,
best for programmatic use), `xml` (raw dump, large). `extended=true` scrolls through
the content and returns one merged tree.

## Working rules

- **Read once, then act.** Every interaction tool appends a compact UI diff
  (added, removed, changed nodes, dialog and activity transitions), so a tree read
  after each tap is wasted. Pass `diff_fresh: true` if the screen may have changed
  on its own, or `diff: false` for a one-line result.
- **Prefer text over pictures.** Use `screenshot` (with `scale=0.5`) only when
  the tree cannot answer, such as WebViews, canvases and games.
- **Use the dedicated tool before `adb_shell`.** `adb_shell` needs a `reason`.
- **Several devices:** call `list_devices`, then `select_device(serial)` once, or
  pass `serial` on each call. `install_apk` (including its default reinstall) and
  `app(action="clear_data")` need an explicit device when several sessions share
  the server.
- **The screen wakes automatically** before screen-dependent tools. A locked
  device with a PIN or password still has to be unlocked.
- **`set_text` is ASCII only** and verifies what it typed in flows.

## Flow label rules (flows are strict, interactive tools are tolerant)

A bare label in a flow matches an element's full text or content-desc exactly
(case-sensitive). `contains:Task` and `regex:^Tasks? \d+$` opt in to partial matching.
Ambiguous labels fail the step; use a more specific label. See
[docs/FLOWS.md](../docs/FLOWS.md) and [docs/FLOW_REFERENCE.md](../docs/FLOW_REFERENCE.md).

## Errors

Every failure is `{code, message, remediation, context}`.

| Code | Meaning and fix |
|---|---|
| `NO_DEVICE` | ADB sees nothing. Connect a device, `adb connect`, or start an emulator yourself. |
| `DEVICE_UNAUTHORIZED` | Accept the USB-debugging prompt on the device. |
| `DEVICE_OFFLINE` | The device vanished. Reconnect it, then retry. |
| `SESSION_REQUIRED` | Pass `serial=` on the call, or `select_device()` first. |
| `DEVICE_BUSY` | Another process holds the lease. Retry, or use another device. |
| `PINNED_MISMATCH` | This server is pinned to a different device. Use the server that owns it. |
| `ELEMENT_NOT_FOUND` | Scroll, or check `get_ui_tree()` for the actual label. |

## Tool profiles

`ANDROID_AUTOMATION_TOOL_PROFILE=lean` advertises 27 UI-loop tools instead of 42 (no
flow, logcat or annotation tools, and no `get_capabilities`). Hidden tools still work
by name. The list is in [docs/TOOLS.md](../docs/TOOLS.md#tool-profiles).
