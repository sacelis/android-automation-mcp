# Changelog

## Unreleased

- New, opt-in (#36): `ANDROID_AUTOMATION_UI_BACKEND=server` reads the view tree from a uiautomator2 server on the device instead of `uiautomator dump` (on an API 34 emulator about 0.3 s on a still screen and 1.0-2.2 s right after an input, against 2.1 s). Needs the new `server` extra. Reads wait for a settled screen. The server listens on port 9008 on all device interfaces while it runs, and sessions sharing a device must use the same backend; see `docs/DEVICES.md`. The default, `dump`, sends the same commands as before.
- A `uiautomator dump` that is killed because a uiautomator2 server is running now fails at once with `UiServerConflict`, naming the cause, instead of after three attempts (#36).
- `tap_text`, `tap_any` and `scroll` reuse dumps for their UI diff (#35). `tap_text` takes 2 dumps instead of 3; `tap_any` takes 2 instead of one per label tried plus two, and matches every label against that one tree; `scroll` takes 2 cold and 1 with a warm cache (2 with `container`) instead of 4 and 3. With `diff: false` nothing changes. In those three, the activity of the "after" state is read again after the action, not served from the 3 s activity cache.
- Resuming a paused run needs only `recovery_context: {run_id}` (#35): the schemas, `_recovery_guidance` (which now carries it ready to send, without repeating `inputs` or `max_iterations`) and the docs no longer ask for the whole context back. Sending the whole context still works.
- `set_text` is faster (#35): it dumps once for the label lookup and reuses that tree to clear, sends the deletes in one command (chunks of 50), and checks for leftover text in the same read-back that verifies what was typed. If leftovers cannot be ruled out (anything but case or number formatting differs), the field is cleared, re-read and typed again. Password fields, empty and non-ASCII text are still re-read right after clearing. If the field at the target's old bounds does not hold the text (the form moved), the focused field is read from the same dump.
- The device liveness check runs once per tool call (again after a failed shell command or 10 s), and the viewport is reused for at most 1 s within a call, dropped by any command that could change it (#35). A device lost mid-call is reported as `DEVICE_OFFLINE`.
- Fix: scroll swipes are clamped to the real screen size, not 1080x1920, so taller and landscape screens get full-length swipes (#35).
- Smaller results (#35): a UI diff on a new screen returns the full screen description instead of the added/removed/modified lists (a dialog also lists its named elements); updates are unchanged.
- Smaller results (#35): `run_flow_with_recovery` and paused `run_flow` results omit empty step fields; a paused result no longer repeats the fallbacks tried (see `prior_attempts`) or an `element` that only repeats `failed_label`.
- `act` steps fail fast (#35): a label that is not found no longer triggers derived fallbacks (up to 8 scrolls and back). `self_heal: true` on a step, explicit `fallbacks`, or a `scroll_to` step opt in; `wait_until` and `scroll_to` also lose their 0.5 s retry in `act`; `assert` keeps it. `run_flow` is unchanged.
- `act` returns the screen when a step fails, even with `return_screen: none`, and reuses the failed tap lookup's tree instead of dumping again (#35).
- The `act` schema and examples chain label steps with no `wait` between them; the docs recommend `wait_until` only for slow content (#35).
- Docs: new section 9b in `docs/FLOWS.md` on what can be checked for animations (no animation assertion; use `assert_log` for app log lines, screen recording by hand, and not `gfxinfo` for gating) (#25).
- Added optional `index` to choose one of several label matches (flow steps tap, long_press, set_text, scroll_to, capture, tap_any; `act` inline steps; tools tap_text, tap_any, set_text, scroll_to_text; recovery fallbacks). Ambiguity errors now suggest index. (#30)
- Fix (#31): `pinch` touches land where asked. The virtual touchscreen was sized from the app area but Android maps it onto the whole display, so y was stretched. It now uses the display size (including a `wm size` override) and converts screen coordinates for rotated displays.
- Fix (#31): the query and fragment of an `open_link` URI are shown as `***` in step labels, failure causes, recovery context and reports. The full URI is still opened.
- New flow/`act` step `open_link: <uri>` (or `{uri, package?}`) opens a deeplink and fails when nothing handles it (#21).
- UI diffs label the change `screen: new screen` or `screen: update`, by how much of the previous content survived; unchanged bars at the top and bottom are ignored. A scroll that replaces nearly everything can read as a new screen (#22).
- New flow/`act` step `assert_log: <regex>` (or `{pattern, tag?, package?, timeout_s?}`) waits for a logcat line logged since the run started, without clearing the buffer. Results show the pattern and match count, never the line (#23).
- New (#19): headless CLI for CI. `android-automation run <flow|suite>...` (also `python -m android_automation run`) with `--apk`, `--serial`, `--input`, `--input-env`, `--artifacts`, `--junit` and `--list`; exit codes 0 passed, 1 flow failed, 2 usage or setup error. No recovery. With no arguments the MCP server starts as before.
- New (#20): run only the affected flows with `--changed-since <ref>` or `--changed-file`, using a top-level `covers:` list of path globs in flows; `--run-all-on` selects everything.

## 2.3.1 (2026-12-15)

- Fix: `pinch` now works. It wrote raw `sendevent` events to a touchscreen evdev node, which never reaches Android's input pipeline (nothing zoomed on any node). It now registers a virtual multi-touch touchscreen with the `uinput` command (no root; axes are screen pixels), injects two slots over interpolated frames, and the device disappears when `uinput` exits; the device name is unique per run and the temp script is always removed. Verified on the API 34 emulator in Google Maps: `out` zooms in, `in` zooms out. Fails with `StepFailed` when `uinput` is missing or errors. The `su` retry and the experimental label are gone; the step config is unchanged.

## 2.3.0 (2026-12-15)

- Fix (#2): `emulator(action="start")` no longer hangs the MCP call. The whole start path has a deadline, `min(EMULATOR_BOOT_TIMEOUT, EMULATOR_START_DEADLINE)` (new, default 90 s), for both the local SDK and the `EMULATOR_API_URL` backends, and `wait_for_device` is capped to what is left of it. The result has `status`: `booted`, `booting` (still coming up; confirm with `list_devices`) or `failed` with `reason`. A dead HTTP session (no pid), a missing serial or a service error falls back to the local SDK when found, else fails with a clear reason. Local start used to raise at the timeout; it now returns `booting`.
- New flow steps: `swipe` (points or `direction`, the finger direction), `scroll`, `scroll_to_end`, `long_press` (label or x/y) and `pinch` (`out` = zoom in, `in` = zoom out; raw `sendevent` multi-touch, fails clearly without a multi-touch device). **`pinch` is experimental, verified only for sendevent delivery:** on the API 34 emulator the events reach the `virtio_input_multi_touch_N` evdev nodes (seen with `getevent`) and the script runs without error, but no on-screen zoom or drag was observed on any of them, so it is unproven end to end. `tap` also takes `{x, y}`.
- `swipe`, `pinch`, `scroll` and `scroll_to_end` get no derived fallback; `long_press` with a label scrolls to it like `tap`.
- `pinch` retries via `su` when the shell user may not write `/dev/input`, and fails clearly when it still cannot. `scroll_to_end` ignores the `canScrollMore` heuristic (always true at a list end) and stops on observed no-movement.

## 2.2.3 (2026-12-15)

- Fix: the view-tree collapse no longer deletes a full-size clickable container together with its children (map markers inside a map view were invisible to `search_elements`, `wait_for_element`, UI diffs and flow assertions). A same-bounds clickable child is dropped as an overlay only when it has no children and no text, content-desc or resource-id.

## 2.2.2 (2026-12-15)

- Fix (#12): a failed step leaves the screen as it found it. When a `tap` (or `tap_any`, `set_text`, `long_press`) label is not found, its scroll fallback now scrolls back by the swipes that moved the list, so a corrected step on resume meets the list where the failed one started. Passing flows and a fallback that finds its target are unchanged.

## 2.2.1 (2026-12-15)

- Examples: `settings_wifi_toggle` declares `ends_on` (the Internet page). The example suite and every example flow validate with no warnings (#6).
- Warnings: a used flow whose first step is `launch`, or a `use` of such a flow, no longer gets the "no starts_on" warning, because it starts its app from any screen.
- `list_flows` takes an optional `dir` to index only that folder (recursive); a missing folder or a file is an error.
- Fix (#4): resuming a suite paused inside a piece re-ran the whole suite when the resume sent the run's `run_id` without the index (`failed_step_index` / `resume_from`). The run record already holds the paused index, so a bare `run_id` now resumes at the paused piece step, and the `run_flow` tool treats it as a resume too. An unknown `run_id` still fails and never starts over.
- Fix (#4): a resumed result carries `resume_from` (the index the call resumed at); it was `null` on a passing resume.
- Docs and tool schema: for a suite piece, `test_patch` takes `step_path: [piece, step]` alone. Sending `step_index` with it is refused (`give step_path or step_index, not both`); the schema text no longer suggests `step_index` for pieces.

## 2.2.0 (2026-12-15)

- Suite recovery and per-piece results (#78):
  - Recovery inside a suite resumes at the failed step of the failed piece (`resume_scope: "piece_step"`, `failed_step_path: [suite step, piece step]`), not at the piece's first step. The piece's vars, inputs and iteration count come from the server record.
  - `test_patch` ops take `step_path: [piece, step]` to edit a step inside a piece, for this run only. A bad op fails the call (`failure.kind: "test_patch"`, resumable).
  - Suite results have `pieces`: one entry per piece with `name`, `status` (`passed`, `passed_after_recovery`, `failed`, `blocked`, `needs_recovery`, `not_run`, ...), `elapsed_s` and `failure?`.
  - `continue_on_failure: true` on a suite: a failed piece is reported and the suite goes on; a piece whose `starts_on` does not hold is `blocked`. Suites only; any other flow with it is invalid.
  - Non-suite flows and the block scope of `if`/`repeat`/`retry` are unchanged.
  - Docs: FLOWS.md "Pieces and suites" covers the resume, patch, continue and result rules.

- Flows as linked pieces (#77):
  - `ANDROID_AUTOMATION_FLOWS_DIR` makes one folder the only flow search dir; a name is found in any subfolder. Two files with one name are an error that lists both paths.
  - Top-level `starts_on` / `ends_on` take the wait_until condition syntax. Failures carry `failure.kind` `starts_on` or `ends_on`, and `run_flow_with_recovery` returns `needs_recovery` for them. `starts_on` reuses the tree the last condition dumped, so a `use` chain costs no extra dump.
  - Top-level `outputs:` copies a sub-flow's listed vars to the caller after a successful `use`; they show in that step's `captures`.
  - `launch` step (`package`, `stop_first`, `clear_data`), sharing the `app` tool's code. The app launch (tool and step) now counts as up when the top task's base activity belongs to the package, which fixes a false failure when another package's screen is in front.
  - Warnings, never errors: a flow over 24 steps (per-flow `max_steps:` or `ANDROID_AUTOMATION_FLOW_MAX_STEPS`); a used flow with no `starts_on`/`ends_on`; an `outputs` var never set.
  - `list_flows` is a compact index (inputs, outputs, starts/ends, uses, steps, suite); `new_flow` writes the new keys as placeholders.
  - Docs: FLOWS.md "Pieces and suites"; `open_settings` launches Settings itself; `examples/flows/settings_suite.yaml`.
- Recovery: a malformed `test_patch` or a `recovery_action` that fails no longer discards the run. The failure carries `resumable: true`; resend the same `recovery_context` with a corrected patch or action (the call still counts toward the cap). The `test_patch` description now names the op fields (`op`, `step_index`, ...).

## 2.1.0 (2026-12-14)

- Fix: `current_activity` in the recovery context (and in `get_recovery_screenshot`) was always empty; it called a function that does not exist. It now reports the foreground activity.
- The recovery context adds `similar_labels` (only when non-empty): the on-screen labels closest to the failed one, to help tell a wrong test label from an app change.
- Fix: a failed `uiautomator dump` no longer returns the previous screen. Each dump attempt is one shell call (`rm -f`, dump, `cat`), so a stale file cannot be read; the XML is taken from the first `<?xml`, and the error text is kept for retries. One adb round trip less per dump (#70).
- Fix: a flow `use` target is resolved relative to the flow file that contains the step first, then the cwd path and flow search dirs by name. The examples use `flow: open_settings.yaml` and no longer need the repository root as cwd (#70).
- `emulator(action="start")` and `stop` work with the Android SDK on this machine: the `emulator` binary (`ANDROID_SDK_ROOT`, `ANDROID_HOME`, then PATH) boots the AVD from `avd=` or `EMULATOR_AVD`, and the call returns the serial once it has booted. `emulator(action="list")` lists AVDs. `EMULATOR_EXTRA_ARGS` adds start flags (#63).
- `EMULATOR_API_URL` has no default now. The HTTP service is used only when it is set; the host-specific error text is gone (#63).
- Unit tests no longer reach a live device: the z-hints scroll and describe tests fake the viewport and window lookups, and the session tests ignore `ANDROID_SERIAL` (#63).
- Smaller tool list, same names and arguments: the `serial` property description is one short, current line (the old one was stale and repeated in every tool schema).
- run_flow / run_flow_with_recovery results over the payload cap stay valid JSON: trailing `steps` are dropped and the result carries `truncated: true` and `steps_omitted`. `status`, `ok`, `failure` and `recovery_context` are kept. Non-JSON text is capped as before.
- Recovery UI summary lines are capped at 80 characters.
- Faster scroll_to and set_text: the scroll reuses the resolve tree and the post-swipe tree, reads the viewport once per call, and clear-before-typing reads the field from the tree it already has. The duplicate 0.3 s sleep after typing is gone. Fallbacks to a fresh dump are unchanged.
- Fix: flow `scroll_to` stopped after one swipe (it read a result key perform_scroll never returns). It now stops at the end of the list only after two swipes that change nothing on screen, or at `max_scrolls`.
- When a label matches several elements and only one is clickable, the step gets a `note` and the flow result a `warnings` list (both only when it happens); tap_text, scroll_to_text, set_text_in and tap_any add `tiebreak`. Matching is unchanged (#64).
- Faster hide_keyboard polling: the device is passed into the window lookup, so each poll reads the device once.

## 2.0.1 (2026-12-14)

- run_flow over MCP releases leases taken by the dispatcher (auto-wake/session init); unlock_emulator auto-detects; get_capabilities reports real tool counts and routing (#57).

## 2.0.0 (2026-12-14)

- Breaking: the legacy YAML Test Agent is removed (run_test, run_test_with_recovery, save_test, list_test_cases, start_test_creation, record_step, get_creation_status and their aliases). Flows are the only automation format. test_patch ops replace_action/set_assertion are removed (#47).
- set_text types text exactly or fails: the field is read back after typing; altered or dropped text is a failure. The `input text` argument is shell-quoted. Non-ASCII typing via ADBKeyBoard is experimental and does not work on API 34 yet (#48).
- Optional flow inputs without a default are rejected at validation (#48).
- Breaking: a missing device no longer cold-starts an emulator; start it explicitly.
- Vanished device errors now report DEVICE_OFFLINE instead of INTERNAL_ERROR.
- Sessionless clients auto-detect the single online device (#49).
- run_flow releases the device lease it acquired; atomic recovery iteration cap; clear unknown-run_id and get_view_xml errors; flows validated once (#50).

## 1.5.2 (2026-12-14)

### Fixed (#44)
- A device lost mid-flow that ADB reports fast (`device '…' not found`, `device offline`, `no devices/emulators found`, connection refused/reset) now ends the run as `status: error`, `failure.kind: device_unreachable` with `on_error` skipped, instead of `failed` / "screen could not be read: tree_error". Applies to tree dumps, screen conditions and tap/swipe/shell steps through one classifier (`device_errors.is_device_unreachable`). The tree dump no longer retries or backs off once the device is gone. "device offline" / "no devices/emulators found" get at most 2 retries 1 s apart in the tree dump; unauthorized counts as device loss; interactive tools return `DEVICE_OFFLINE` instead of `INTERNAL_ERROR`. A uiautomator failure on a live device stays `failed`.

Fixes #44.

## 1.5.1 (2026-12-14)

### Fixed (flow set_text, #43)
- `set_text` now targets Compose text fields whose label/placeholder is rendered inside the field (a child of the EditText, or a node within its bounds). Containment has the highest priority, then own text/hint/desc, below, beside. Exact (or `contains:`/`regex:`) matching, ambiguity failures, and non-editable rejection are unchanged; two fields containing the same label fail as ambiguous.

Fixes #43.

## 1.5.0 (2026-12-14)

### Fixed (flow recovery, #38)
- `run_flow_with_recovery` no longer crashes: results are JSON-serializable and the guidance no longer embeds the result in itself, so needs_recovery -> recovery_action -> resume works through the tool.
- Recovery never writes the flow file. `test_patch` applies to the in-memory flow for this run only; the patched flow is re-validated (an invalid patch fails the run, `failure.kind: "test_patch"`). `set_assertion` is rejected on flows (it adds an unknown key).
- Resumable state is server-side: on the first `needs_recovery` the server creates a run record (uuid `run_id`, vars, bound inputs, cumulative patches, history, iteration count) in a bounded LRU registry. The client sends back only the `run_id`; client-sent vars/patches/counters are ignored. An unknown/expired/other-flow `run_id`, or a resume without one (plain `run_flow` `resume_from` included), fails with "unknown or expired recovery run".
- Iteration cap per run (default 5, hard max 10, fixed when the run starts): exceeding it fails with "recovery iteration cap reached" and the run stays exhausted, so re-sending the same context fails again.
- Resume keeps the vars captured before the failure and does not need the original inputs again.
- A recovery action returning `ok: false` is reported and the run stays `failed`.
- A failure inside a block re-runs the whole block on resume; it is listed in `rerun_blocks` and counts as recovery.
- Derived self-heal scrolling is documented (up to 8 scrolls) and never runs with `self_heal: false`.

### Added
- Status `passed_after_recovery` (`ok: true`) for a run that skipped a step, used a recovery action or test_patch, re-ran a block, or self-healed, with top-level `recovered`, `recovery_actions`, `skipped_steps`, `patched_steps`, `self_healed_steps`, `rerun_blocks`. `act` reports `passed_after_recovery`, `recovered` and `self_healed_steps` the same way. Callers that treated `status == "passed"` as the only success should use `ok`.
- `recovery_context` gains `run_id`, `failed_path`, `resume_scope` (`step`|`block`), `vars` (informational).

Fixes #38.

## 1.4.1 (2026-12-14)

### Fixed (flow authoring contract)
- **Misplaced step-level keys.** `self_heal`, `optional`, `fallbacks`, `name`, `goal`, `hint` inside an action's config (`tap: {label: X, self_heal: false}`) are rejected by `validate_flow`/`run_flow` (`invalid_flow`) with a message naming the step and the correct placement. They were silently ignored.
- **Unresolved `${var}`** fails the step (`failure.kind: "unresolved_var"`, names the variable and field); it is no longer typed literally, self-healed or retried. `$${` is the escape for a literal `${`.
- **`inputs:` are enforced** before the first step: missing required inputs and wrong types (`string`/`number`/`bool`) give `invalid_flow`. New long form `name: {type, default, required, description}`; `name: type` still means required. `run_flow` now also validates the flow itself (inline `act` lists included) and returns `invalid_flow` with `errors`.
- **Lazy rendering:** each step renders right before it runs, so a `capture` inside `if`/`repeat`/`retry` is visible to later steps of the block, each repeat iteration re-renders, and loop/`if` conditions render per evaluation.
- **`wait_until` `var` conditions** now see the flow's vars.
- `flows/join_restaurant.yaml`: `optional: true` moved to step level (it was ignored inside `tap`, so that step is now actually optional).
- Flows that relied on a literal `${x}` pass-through, or put step-level keys inside an action config, now fail loudly (see above).

Fixes #37.

## 1.4.0 (2026-12-14)

### Changed (result contract — `run_flow`)
- **Outcome model.** `run_flow` now returns `status` `passed` | `passed_with_failures` | `failed` | `error` (plus `invalid_flow`) and a boolean `ok`. A failing flow is `failed` (was `needs_recovery` with an empty `error`); `needs_recovery` is only returned when recovery is requested (`recovery: true`, `resume_from`, or `run_flow_with_recovery`). `recovery_context` is `null` unless recovery was requested.
- **Top-level `failure`** (`index`, `action`, `label`, `cause`, `path`, `step_path`) names the innermost failing step and its nesting path (`use:login > if > tap 'X'`), through `use`/`if`/`repeat`/`retry`; failing blocks keep their `children`. `error` carries the cause.
- **MCP `isError`** is set on a flow tool result with `ok: false`.
- **`on_error`** steps now run on failure and report separately as `on_error: {ran, ok, steps, failure?}`; they never change the flow's status and are no longer appended to `steps`.
- **Optional failures** make the status `passed_with_failures` (`ok: true`) with `optional_failures` count and details.
- **Device loss**: a step exceeding `FLOW_STEP_TIMEOUT_S` (default 120 s, plus its declared waits) ends the run with `status: "error"`, `failure.kind: "device_unreachable"`.
- Callers that checked `status == "needs_recovery"` or `status == "passed"` from plain `run_flow` should use `ok`.

Fixes #36.

## 1.3.1 (2026-12-14)

### Fixed
- Flows (#35): bare labels in `tap`/`tap_any`/`set_text`/`scroll_to`/`capture` and `element`/`not_element`/`gone` conditions now match the full text or content-desc exactly (case-sensitive, trimmed) instead of falling back to a case-insensitive substring. Partial matching is explicit: `contains:<text>` / `regex:<pattern>`.
- Flows: an unreadable UI tree now fails the step with "screen could not be read" for every condition (incl. `not_element`, `wait_until gone`, `if`) instead of reporting the element absent.
- Flows: `set_text` only targets editable fields; same-text headings are no longer typed into. Ambiguous matches fail deterministically.
- Interactive tools (`tap_text`, `search_elements`, ...) keep their tolerant matching.

## 1.3.0 (2026-12-10)

### Added
- **Config file support** — YAML at `.android-automation.yaml` (cwd), `~/.config/android-automation.yaml`, `/etc/android-automation.yaml`; env vars override
- **`get_capabilities` tool** — Auto-discovery: version, devices, features, env config, routing rules
- **Structured error codes** — 25+ codes (`NO_DEVICE`, `SESSION_REQUIRED`, `PINNED_MISMATCH`, `DEVICE_BUSY`, etc.) with message, remediation, context
- **`get_ui_tree(format="objects")`** — Structured JSON for programmatic UI access (bounds with centerX/centerY, resourceId, flags, children)
- **Skill file** — `skills/android_automation.md` (92-line agent runtime guide)
- **Documentation** — Deployment patterns for single/multi/session-aware in README.md & AGENTS.md

### Changed
- All errors now return `{code, message, remediation, context}` instead of raw strings
- Tool profiles: `full`=49 tools, `lean`=28 tools (added `get_capabilities` to both)
- `get_capabilities` advertised in both profiles

### Fixed
- Unidentified callers never fall back to another session's device (explicit `SESSION_REQUIRED` error)
- Schema budgets updated for new tool

---

## 1.2.1 (2026-11-20)

### Fixed
- Emulator boot timeout handling
- Package resolution via aapt/aapt2 with multiple fallback paths
- UI diff cache invalidation timing

---

## 1.2.0 (2026-11-14)

### Added
- **Multi-session device leases** (#29) — per-device filesystem leases with FIFO queue
- **Session-scoped selection** (#31) — `select_device` keyed by `ai.opencode/sessionID`
- **Per-call `serial` routing** — route one call without changing session default
- **Destructive call guards** — `wipe_data`/`force_reinstall`/`clear_data` require explicit device when sessions shared

---

## 1.1.0 (2026-10-30)

### Added
- Flow engine — composable YAML automation with variables, control flow, self-healing
- Test agent — record/save/run YAML tests with goal-first mode
- `act` tool — inline step list with shorthands (`tap_text`, `wait`, `assert`)
- UI diff by default on interactions — compact before/after tree comparison
- Payload budget — transport cap (12 KB), diff snapshot cache (8s TTL)

---

## 1.0.0 (2026-10-15)

### Initial release
- Core MCP tools: tap, swipe, scroll, set_text, press_key, input_pin
- Inspection: screenshot, get_ui_tree, get_screen_description, search_elements, wait_for_element
- Device lifecycle: list_devices, select_device, emulator (setup/start/stop), device_power
- App management: install_apk, app (launch/stop/clear_data), run_as_sqlite3
- Logcat: search_logcat, clear_logcat
- Annotations: toast/box/arrow on screenshots
- ADB escape hatch: adb_shell