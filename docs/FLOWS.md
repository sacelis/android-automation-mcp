# Writing and running flows

A flow is a YAML file of steps that the engine runs on one connected Android
device. This guide covers how to author flows that behave predictably, how to
read a result, and how recovery and devices work.

Reference material lives elsewhere, so this guide links rather than repeats it:

- [FLOW_REFERENCE.md](FLOW_REFERENCE.md): the full step table, match-spec rules,
  outcome table and self-healing table.
- [examples/](../examples/README.md): complete flows that run against the stock
  Android Settings app.
- [TOOLS.md](TOOLS.md): the tool list, including the flow tools.

## 1. Choose an entry point

| Tool | Use it for |
|---|---|
| `act` | A short inline step list with no file. Ad-hoc only. |
| `run_flow` | A committed YAML file you parameterise and re-run. |
| `run_flow_with_recovery` | The same flow, when you want the AI to step in on a failure. |

`act` steps fail fast: no derived [fallbacks](FLOW_REFERENCE.md#self-healing), so a
missing label is reported at once with the current screen. The exception is
`assert`, which keeps its 0.5 s wait and one retry. To opt in, set
`self_heal: true` on the step (nested steps each need their own), declare
`fallbacks`, or use a `scroll_to` step. Flows run by `run_flow`, including ones an
`act` step calls with `use`, keep self-healing. A label tap already settles 0.8 s,
so chain label steps directly. Use `wait_until` only for slow content (network,
loading): each poll costs a UI dump. Coordinate taps do not settle.

## 2. Write, validate, run

1. Scaffold (optional): `new_flow` with `name` writes a skeleton to
   `~/.android-automation/flows/<name>.yaml`, or to `out_dir` if given.
2. Validate without a device: `validate_flow` with `path` (a file or a flow name).
   It returns `{ok, flow}` or `{ok: false, error}`. Fix every error before running.
3. Run: `run_flow` with `path_or_name` and optional `inputs`. Branch on `ok`.

A bare name is searched in `<cwd>/flows`, then `~/.android-automation/flows`,
then a `flows/` directory next to the `android_automation` package, for the
directories that exist (`android_automation/flows/library.py`). Set
`ANDROID_AUTOMATION_FLOWS_DIR` to use one folder instead: it is then the only
folder searched, and a name is found in any subfolder of it (see
[Pieces and suites](#13-pieces-and-suites)). A file path works
too, for example `examples/flows/settings_wifi_toggle.yaml`.

## 3. Worked example: login, action, assertion, on_error

Save as `flows/checkout_pay.yaml`. This flow is validated in section 11.

```yaml
name: checkout_pay
description: Sign in, add an item, pay, and check the receipt total.
inputs:
  email: string
  password: string
  item:
    type: string
    default: "Coffee"
vars:
  receipt_total: ""
steps:
  - wait_until:                  # start state: wait for the screen we expect
      element: "Sign in"
      timeout_s: 15
    name: on login screen
  - set_text:
      label: "Email"
      value: "${email}"
  - set_text:
      label: "Password"
      value: "${password}"
  - tap:
      label: "Sign in"
    name: submit login
  - wait_until:
      element: "Menu"
      timeout_s: 20
  - tap:                         # action
      label: "${item}"
    name: add item
  - tap:
      label: "Pay"
  - capture:                     # read a value for a later check
      var: receipt_total
      from:
        label: "Total"
  - assert:                      # assertion: the fail-fast check
      var:
        name: receipt_total
        matches: "regex:^\\$\\d+\\.\\d{2}$"
    name: receipt total is a price
  - assert:
      element: "Receipt"
on_error:                        # cleanup and diagnostics only
  - screenshot:
      to: "failure_${flow_error}.png"
  - log:
      message: "checkout_pay failed: ${flow_error_cause}"
```

What happens:

- `ok` is `true` only if every non-optional step passed. A failed `assert`
  stops the run with `status: "failed"`.
- `on_error` runs after a `failed` run. Its result is reported apart from the
  flow's own status and never turns a failure into a pass.
- Run it with `run_flow` and `{"path_or_name": "checkout_pay", "inputs": {"email": "...", "password": "..."}}`.
  Secrets come from the caller's environment, never from the flow file.

## 4. Start state

The engine does not navigate and does not check where the device is. Every
flow must begin from a screen it knows:

- Either open with a `wait_until` on an element of the expected first screen
  (as above), or navigate there in the first steps, or write the precondition
  in `description:` and let the caller guarantee it.
- Matching is by label, not by coordinates, so a flow survives a different
  device resolution. It does not survive a different screen. Coordinate steps
  (`tap`/`long_press` with `x`,`y`, and `swipe` with points) do not.

Gesture steps beyond label taps: `long_press` (label or x/y), `swipe`
(points or `direction`; `direction` is the finger direction, the opposite of
`scroll`), `scroll`, `scroll_to_end` and `pinch` (`direction: out` = zoom in,
`in` = zoom out; a virtual multi-touch screen via Android's `uinput`, no root,
fails clearly when `uinput` is unavailable). `swipe`, `pinch`, `scroll` and `scroll_to_end` get
no derived fallback. Full config in FLOW_REFERENCE.md.

## 5. Labels

Steps that take a `label` (`tap`, `tap_any`, `set_text`, `scroll_to`,
`capture`) and the `element` / `not_element` / `gone` conditions use the same
matcher, `android_automation/resolver.py` (`parse_label_spec`, line 46).

| Form | Matches |
|---|---|
| `"Tasks"` (bare) | Full text or content-desc exactly. Case-sensitive. Surrounding spaces are trimmed. |
| `exact:Tasks` | Same as bare. |
| `contains:Task` | Case-sensitive substring of text or content-desc. |
| `regex:^Tasks \d+$` | `re.search` on text or content-desc. Invalid regex fails the step. |

Rules that follow from the code:

- `"Task"` does not match `"Tasks"`. Resource-ids are never matched in flows.
- Text is preferred over content-desc. A text match beats a desc match.
- Several candidates at the same preference are ambiguous, unless exactly one is
  clickable (see below). `tap`, `scroll_to`,
  `capture` and `set_text` fail with `... ambiguous (N matches) - use a more
  specific label`. `tap_any` skips an ambiguous label. Presence conditions
  pass if at least one element matches.
- Clickability decides between matches. Candidates that are equally clickable
  (all clickable, or none) are ambiguous. If exactly one candidate is clickable,
  the resolver picks it and the step gets a `note`, and the run's `warnings` list
  gets the same line with the step path.

**Ambiguity example.** Suppose a screen's title and one of its bottom tabs both
read "Inbox". With both clickable (or both not), a bare `tap: "Inbox"` fails as
ambiguous. If only the tab is clickable, the resolver taps the tab and the step
note says so: `label 'Inbox' matched 2 elements; chose the only clickable one
(bounds ...)`. Check the `warnings` list when that choice is not what you meant.
`element: "Inbox"` passes in every case. Flows cannot choose between two
identical labels by resource-id. If the app sets a distinct content-desc on one of
them, use that text. Otherwise assert presence and tap a different, unique label.

**screen_has** is a different check. It is a case-insensitive substring over
all visible text and content-desc (`flows/assertions.py:216-228`).
`screen_has: "inbox"` matches "Inbox", "Inbox zero" and "Shared inbox".
Use it for "some text appears", not for an exact label.

**Unreadable screen.** If the UI tree cannot be read, every screen condition
and label action fails with `screen could not be read`. A dead device never
reads as "absent" (`flows/errors.py`, `flows/assertions.py`).

## 6. set_text

`set_text` taps the field, clears it, types the value, and reads the field
back (`text_entry.py` `enter_text`, `verify_field`).

- **Mismatch fails.** If the field does not hold the typed text after a second
  read (0.5 s apart), the step fails with `text mismatch after typing: expected
  ... but the field holds ...`.
- **Formatting is tolerated.** The check is an ordered, case-insensitive
  subsequence after NFC normalisation, with whitespace removed from the expected
  value only. `12345` matches `$12.345`. Extra characters in the field are
  allowed, so `12345` also matches `1a2b3c4d5`. Keep test data simple.
- **Leftovers are ruled out.** After clearing old text, anything that differs
  beyond case and number formatting (a leading currency symbol, separators
  between digits) makes the step clear the field again, re-read it and retype
  once. The tolerant check above then decides.
- **Moved fields.** If the field at the old bounds does not hold the value, the
  focused field is read from the same dump. If leftovers are suspected in a
  field that no longer has the focus, the step fails instead of retyping.
- **Password fields** are typed but not verified; the step passes with a note.
- **Empty `value`** clears the field and is not verified.
- **Use ASCII test data.** Non-ASCII typing (ñ, accents, emoji) is not
  supported yet (#48). Without the ADBKeyBoard IME the step fails with
  `cannot type non-ASCII character(s)` and types nothing. With ADBKeyBoard
  installed, on API 34 Compose fields the text currently does not arrive and the
  step fails with `text mismatch after typing`. Either way the step fails; it
  never passes with altered text (`Pena` does not match `Peña`).

## 7. Inputs and variables

Declare inputs under `inputs:`. Two forms:

```yaml fragment
inputs:
  code: string                 # short form: required, typed
  table:                       # long form
    type: number               # string | number | bool (default string)
    default: 1                 # a default makes it optional
    description: "Table number"
```

- Types: `string`, `number`, `bool`. Aliases: `str`, `int`, `integer`, `float`,
  `boolean`. Values bind as strings (`true` / `false` for bool).
- **An optional input must have a default.** `required: false` without
  `default:` is a validation error. Write `default: ""` if empty is fine.
- A required input is satisfied by `inputs`, by its own `default`, or by a
  matching `vars:` entry. Otherwise the run is `invalid_flow` before any step.
- Precedence: `vars:` < input defaults < passed inputs. Undeclared inputs pass
  through unchanged.
- `${name}` is replaced in step configs right before each step runs. A
  reference to an undefined name fails that step with `failure.kind:
  "unresolved_var"`. The text is never typed literally and is never retried.
- A literal `${` is written `$${`. `"cost $${x}"` types `cost ${x}`.
- Rendering is a single pass: a value that contains `${other}` is not expanded.
- Captures (`capture`) add vars that later steps can use. In `on_error`,
  `${flow_error}` is the flow name and `${flow_error_cause}` is the cause.

## 8. The result contract

Branch on `ok`. Read `status` only to say which kind of result it was.

| `status` | `ok` | Meaning |
|---|---|---|
| `passed` | true | Every step passed. |
| `passed_after_recovery` | true | Passed, but needed recovery: a step was skipped, a `recovery_action` or `test_patch` was used, or a step self-healed. Never reported as plain `passed`. |
| `passed_with_failures` | true | Passed, but `optional: true` steps failed. See `optional_failures`. |
| `failed` | false | A non-optional step failed, or a recovery run was refused (bad `run_id`, cap reached, bad patch, failed recovery action). |
| `error` | false | The run could not complete: device unreachable, or nesting too deep. |
| `needs_recovery` | false | Only when recovery was asked for. See section 9. |
| `invalid_flow` | false | Failed validation or input binding before any step ran. `error` names the problems. |

Whenever `ok` is false, the top level has:

- `error`: the cause, as text.
- `failure`: the innermost failing step.
  - `index`: the top-level step index.
  - `action`, `label`, `cause`: the innermost failing action, its label, and why.
  - `path`: the nesting, for example `use:checkout > if > tap 'Pay'`.
  - `step_path`: the indices along that path, for example `[2, 0, 0]`.
  - `kind`: set for some failures. Values in the code: `device_unreachable`,
    `unresolved_var`, `nesting`, `recovery_run`, `recovery_cap`,
    `recovery_action`, `test_patch`, `starts_on`, `ends_on`. `starts_on` and
    `ends_on` are screen checks on the flow itself (see section 13).
- `on_error`: present when the flow has an `on_error` block.
  - `{ran: false, skipped_reason: "device_unreachable"}` when the device is gone.
  - `{ran: true, ok, steps, failure?}` otherwise. `ok` is false only if an
    `on_error` step itself failed. The flow's `status` does not change.

Example of a failed run (abridged, shape only):

```json
{"status": "failed", "ok": false, "error": "tap: 'Pay' not found (not_found)",
 "failure": {"index": 6, "action": "tap", "label": "Pay",
             "cause": "tap: 'Pay' not found (not_found)",
             "path": "tap 'Pay'", "step_path": [6]},
 "on_error": {"ran": true, "ok": true, "steps": []}}
```

Optional failures show in `optional_failure_details`. Self-healed steps show in
`self_healed_steps`. An MCP result with `ok: false` also has `isError: true`.

A suite (section 13) also has `pieces`: one entry per piece, in order.

## 9. Recovery

Use `run_flow_with_recovery` (or `run_flow` with `recovery: true`) when a
failure should pause for the AI instead of ending the run.

1. **First call.** A failing step returns `status: "needs_recovery"` with a
   `recovery_context` and a `_recovery_guidance` block. The context holds the
   screen text, `failed_path`, `failed_step_index`, `resume_scope` (`step` or
   `block`) and a server-generated `run_id`.
2. **Second call.** Send the same `path_or_name`,
   `recovery_context: {run_id: "<run_id>"}`, and optionally:
   - `recovery_action`: one device fix, `{action, params}`. Actions:
     `tap`, `scroll_to`, `set_text`, `press_key`, `tap_any`, `swipe`, `wait`,
     `skip` (`recovery.py:475-551`). `skip` resumes at the next step; every
     other action retries the failed step. An action that returns `ok: false`
     fails this call with `failure.kind: "recovery_action"`.
   - `test_patch`: a list of ops applied to the in-memory steps:
     - `replace_step`: `{op, step_index, step}`
     - `update_step`: `{op, step_index, fields}` (merged into the step)
     - `insert_step`: `{op, step_index, step, before?}` (after the index unless `before: true`)
     - `remove_step`: `{op, step_index}`
     - `skip_step`: `{op, step_index}` (marks the step `optional`)

     In a suite, an op targets a step inside a piece with `step_path: [piece, step]`
     alone. Do not send `step_index` with it (the call fails: `give step_path or
     step_index, not both`). For example `{op: update_step, step_path: [2, 6], fields: {...}}`.
     See section 13.

     An unknown op or an invalid result fails this call with `failure.kind:
     "test_patch"`.

   In both cases the failure has `resumable: true` and the run is kept: resend
   `recovery_context: {run_id}` with a corrected patch or action. The call still
   uses one iteration of the cap.
3. **Patches apply to this run only.** The flow file is never written. Earlier
   patches are replayed on each resume from the server record.
4. **Cap.** Each resume uses one iteration. The default is 5. `max_iterations`
   sets it, and the hard maximum is 10 (`recovery.py:253-266`). When the cap is
   reached, the run fails with `recovery iteration cap reached` (`kind:
   "recovery_cap"`). The record stays exhausted, so resending the same `run_id`
   fails again.
5. **Block failures.** A failure inside `use`, `if`, `repeat` or `retry` has
   `resume_scope: "block"`. Resuming re-runs the whole top-level block and lists
   it in `rerun_blocks`.
6. **Pieces of a suite.** A failure inside a piece has `resume_scope: "piece_step"`
   and `failed_step_path: [suite step, piece step]`. Resuming starts at that step of
   that piece, not at its first step. Nothing before it is re-run.
7. **Screen after a failed step.** The scroll fallback of a step that fails (for example
   a `tap` whose label is missing) scrolls back by the swipes that moved the list, so the
   screen is left as the step found it. A resumed or patched step then runs on that
   same screen, even though earlier steps are not replayed.

**Where the state lives.** Vars, bound inputs, patches and the iteration count
are stored in this server's memory only (`recovery.py`, a 256-entry LRU). The
client sends back only `run_id` (`_recovery_guidance.next_call_args` has it ready
to send). Sending the whole `recovery_context` also works, but is not needed. A
server restart expires every run, and so does a different client or process. A
resume with an unknown `run_id` fails with `kind: "recovery_run"` and the message says to rerun the flow from the start.
Rerun the flow after any restart. Do not try to resume it.

Example of the loop:

```text
run_flow_with_recovery {path_or_name: checkout_pay, inputs: {...}}
  -> status needs_recovery, recovery_context.run_id = R, failed_step_index = 6
run_flow_with_recovery {path_or_name: checkout_pay,
                        recovery_context: {run_id: R},
                        recovery_action: {action: "scroll_to", params: {label: "Pay"}}}
  -> status passed_after_recovery  (recovery_actions and skipped_steps list what happened)
```

## 9a. Running towards a goal

Give the agent the goal in plain language, for example "Turn Wi-Fi off in
Settings and leave it off". Add `goal` and `hint` to a step to help the agent
when that step fails: `goal` says what the step is for, and `hint` gives a
tip about the screen. They sit beside the action, as `name` does.

Example, the `turn Wi-Fi off` step of `examples/flows/settings_wifi_toggle.yaml`
with both keys added (the shipped file does not have them):

```yaml
  - tap:
      label: 'regex:^Wi.Fi$'
    name: turn Wi-Fi off
    goal: "Wi-Fi is off: the Internet page no longer shows Add network"
    hint: "Labels are for API 34, English. Compare with similar_labels before patching."
```

Run it with `run_flow_with_recovery` and `{"path_or_name": "examples/flows/settings_wifi_toggle.yaml", "inputs": {"restore": false}}`.
If the Wi-Fi label does not match, the first call returns `needs_recovery`
with `goal` and `hint` in `recovery_context`. The agent then resumes (section 9)
with a `recovery_action` or `test_patch`.

## 9b. Animations: what can be checked

The tool does not verify animations. It has no animation or frame assertion,
and no video recording step. What you can do today:

- **Log line from the app.** If the app logs when an animation starts or ends,
  check that line with `assert_log` (see [Asserting on app logs](FLOW_REFERENCE.md#asserting-on-app-logs)).
  The app must add the log line itself. This shows the code path ran, not that
  the animation looked right.

  ```yaml
  - tap: { label: "Settings" }
  - assert_log: { pattern: "transition end: settings", tag: "MyApp", package: "com.example.app" }
  ```

- **Screen recording, outside the tool.** `adb shell screenrecord` records the
  screen for a person to watch. It can show whether a back or dismiss transition
  animated or cut instantly, and a screen that never settles. It cannot time a
  forward transition, because app load time is mixed in, and it cannot judge how
  an animation looks.
- **`adb shell dumpsys gfxinfo <package>`** reports frame counts and janky %. In
  the investigation it did not separate animations on from off, so do not gate
  on it.
- **Exact timing or intermediate states** need the Compose test clock or Espresso
  tests inside the app project.

Evidence: one API 34 emulator with system apps (Settings, Clock). The numbers are
in [issue #25](https://github.com/sacelis/android-automation-mcp/issues/25).

Turning animator scales off makes flows steadier, but then nothing animates.

## 10. Devices and leases

- **Choosing a device.** Pass `serial` on the tool call (tool schemas expose it,
  `server.py:118-127`). Without it, a single connected device is
  used automatically. With several devices and no `serial`, the call fails and
  lists them (`tests/test_device_resolution_49.py`).
- **No implicit emulator start.** Nothing starts an emulator as a side effect.
  If the device is missing, the run fails. Start your emulator
  yourself, confirm it with `list_devices`, then rerun
  (`tests/test_device_resolution_49.py:78`).
- **Device loss.** A step that cannot reach the device ends the run with
  `status: "error"` and `failure.kind: "device_unreachable"`. Each step has a
  wall-clock budget, `FLOW_STEP_TIMEOUT_S` (default 120 s, `config.py:153`), plus
  any wait the step declares. ADB errors that say the device is gone fail
  fast, without waiting for the step timeout. Check the device before starting the next run, because an action from
  the abandoned step may still have landed ([FLOW_REFERENCE.md](FLOW_REFERENCE.md), device loss).
- **Leases** (see [DEVICES.md](DEVICES.md)). A device is leased to one session at a time; a second session
  waits, then gets a busy error. `run_flow` and
  `run_flow_with_recovery` release the lease they took when the run ends, for
  any status and for exceptions, including a lease the dispatcher took for the
  call (`tools.py:2395-2397`, `device.py:276`;
  `tests/test_dispatch_lease_57.py:106,117`). A lease the session already held
  before the call stays held (`tests/test_dispatch_lease_57.py:126`).
- **unlock_emulator.** Clears a lease that a crashed session left behind. It
  finds the device the same way as other tools, so `serial` is optional when
  one device is connected (`tools.py:1951`; `tests/test_dispatch_lease_57.py:138`).
  Do not use it to take a device from a session that is still running.

## 11. Running from Python

Outside an MCP client, call the handler directly. The handler returns a list of
text items; the first holds the result JSON. It is the same code path the MCP
server uses.

Environment, set before the first import (config is read at import time):

- `PYTHONPATH`: the repo root, if the package is not installed.
- `DEVICE_LEASES_DIR`: a writable directory shared by every process that uses
  the device. Default: `<SCREENSHOT_DIR parent>/.leases` (`config.py:75`).
- `ANDROID_SERIAL`: the device serial. Needed when more than one device is
  connected (`config.py:67`).

```python
import json
import os

os.environ.setdefault("DEVICE_LEASES_DIR", os.path.expanduser("~/.android-automation/leases"))

from android_automation import tools  # noqa: E402

args = {
    "path_or_name": "checkout_pay",
    "inputs": {
        "email": os.environ["TEST_EMAIL"],
        "password": os.environ["TEST_PASSWORD"],
    },
}
out = tools.handle_run_flow(args)
result = json.loads(out[0].text)
print(result["status"], result["ok"])
```

Run it with `PYTHONPATH=/path/to/android-automation-mcp python3 script.py`.
Keep credentials in the environment, never in the script.

### From the command line and CI

`android-automation run` (or `python -m android_automation run`) runs flows with
no MCP client, through the same resolution and engine. There is no AI recovery: a
failed step fails the flow.

```bash
android-automation run smoke_suite --apk app-debug.apk \
  --input-env password=TEST_PASSWORD --artifacts out/shots --junit out/flows.xml
android-automation run --flows-dir flows --changed-since origin/main \
  --run-all-on '**/*.gradle.kts' --run-all-on 'gradle/**' --list
```

| Option | Meaning |
|---|---|
| `FLOW ...` | Flows or suites, by name or path. None: every `*.yaml` under the flows folder. |
| `--flows-dir DIR` | The one flows folder. Default: `ANDROID_AUTOMATION_FLOWS_DIR`; with no `FLOW`, also `./flows`. |
| `--apk FILE` | Install first, keeping app data. Use `launch` with `clear_data: true` for a clean start. |
| `--serial` | Device. Default: `ANDROID_SERIAL`, else the only connected one. |
| `--input k=v`, `--input-env k=ENVVAR` | Flow inputs, given to every flow (repeatable). Values are masked in the output and the JUnit report (values of 3 or more characters). Screenshots are not masked. |
| `--artifacts DIR` | Screenshots go to `DIR/<flow name>/`. |
| `--junit FILE` | JUnit XML, one test case per flow. |
| `--changed-since REF`, `--changed-file PATH` | Run only the affected flows (see below). |
| `--run-all-on GLOB` | A changed file matching it selects every flow (repeatable). |
| `--list` | Print the selection and the reason; no device is used. |

Exit codes: `0` passed, also when nothing is selected; `1` a flow failed; `2`
usage or setup error (unknown or invalid flow, missing input, install or device
problem).

#### Running only the affected flows

Selection is opt-in. A flow declares the sources it tests in a top-level
`covers:` list of globs, relative to the git repository root (`*` and `?` stay
inside one folder, `**` crosses folders):

```yaml fragment
name: checkout
covers:
  - app/src/main/java/com/example/app/checkout/**
  - app/src/main/res/layout/checkout_*.xml
```

A flow covers what it runs, so it is selected when a changed file is its own file
or matches its `covers`, or the same is true of any flow it reaches through
`use`. A flow that nothing matches is skipped, so list build files and shared
code in `--run-all-on`. A `use` target that cannot be read, or contains `${...}`,
also selects the flow.

`--changed-since REF` compares with the merge base of `REF` and `HEAD`, and
includes uncommitted and untracked files. CI needs enough git history for the
merge base (with GitHub Actions, `actions/checkout` with `fetch-depth: 0`).

A selected piece is not run a second time when a selected suite always runs it
(a top-level `use` that is not `optional`). The same holds when the piece cannot
start on its own (a `starts_on` without a first `launch`, or an input that was
not given) and another selected flow uses it. This also applies when no `FLOW` is
named; named flows without a change option all run.

## 12. Validated examples

The worked example in section 3 is a complete flow and passes `validate_flow`
with no device attached. Blocks marked `yaml fragment` are partial snippets and
are not checked. To check a flow yourself:

```bash
PYTHONPATH=/path/to/android-automation-mcp python3 -c '
import json, sys
from android_automation import tools
print(json.loads(tools.handle_validate_flow({"path": sys.argv[1]})[0].text))
' flows/checkout_pay.yaml
```

## 13. Pieces and suites

Long flows are hard to write and to fix. Split them into pieces: small flows,
each with one job, that other flows call with `use`. A suite is a flow whose
steps are all `use`.

Rules:

- **One intent per flow.** A piece opens one page, reads one value or changes
  one setting. Name it after that intent (`open_settings`, `settings_storage`).
- **Navigation is a piece, and it is reused.** Getting to a screen lives in its
  own flow. Tests that need the screen `use` it instead of repeating its taps.
- **Tests compose pieces.** `list_flows` reports a suite with `suite: true`.
- **Declare the screens.** `starts_on` states the screen a piece expects before
  its first step. `ends_on` states the screen it leaves, and is waited for after
  its last step. Both take the wait_until condition syntax (`element`,
  `not_element`, `screen_has`, `var`, `equals`, `gone`). `ends_on` also takes
  `timeout_s` (default 10); `starts_on` is checked once, without waiting. A
  broken link fails at the boundary with `failure.kind` `starts_on` or
  `ends_on`. A `use` failure's cause names the calling step, so the link is easy
  to find.
- **Pass data both ways.** `with:` passes inputs in. `outputs:` lists the vars a
  piece hands back: after a successful `use`, each listed var is copied into the
  caller and shows in that step's `captures`. A listed var that no step sets is an
  empty string (validation warns about it). Unlisted vars do not leak.
- **One flows folder.** Set `ANDROID_AUTOMATION_FLOWS_DIR` to one folder. A name
  (`use: login`) is found in any subfolder. Two files with the same name are an
  error that lists both paths.
- **List another folder.** `list_flows` takes an optional `dir`: only that folder is
  indexed (recursively), with paths relative to it. A missing folder or a file is an
  error. Without `dir`, the search dirs are used as before.
- **Keep pieces short.** A flow with more than 24 steps gets a warning. Nested
  steps count; `use` targets do not. Raise the limit with `max_steps: N` in the
  flow, or with `ANDROID_AUTOMATION_FLOW_MAX_STEPS`. Warnings never fail a run.

A flow that uses another flow without `starts_on` or `ends_on` gets a warning in
`validate_flow` and in the run result. Nothing is checked for that piece, so the
warning is a reminder, not an error.

**Recovery in a suite.** A suite is a flow whose steps are all `use`. With
`recovery` on, a failed piece pauses the run (`needs_recovery`) at the failed step
inside it. The run's `recovery_context` has `failed_step_index` (the suite step, which
is the piece) and `failed_step_path` (`[suite step, piece step]`). Resume with
`recovery_context: {run_id}`:

- `recovery_action` (or none) applies to the failed step of the piece. `skip` moves
  past that step inside the piece. The piece's own vars, inputs and recovery
  count are kept in the server record, as for a flow.
- `test_patch` ops with `step_path: [piece, step]` edit that piece for this run only.
  The op is validated when the call arrives: a bad index, a piece already run, or a
  piece that fails validation fails the call (`failure.kind: "test_patch"`, resumable).
  A patch stays in force for the rest of the run, including a later pause.
- A piece that has already run cannot be patched in the same run.

**Per-piece results.** A suite's result has `pieces`, one entry per piece, in order:

```json
"pieces": [
  {"name": "piece_a.yaml", "status": "passed", "elapsed_s": 1.2},
  {"name": "piece_b.yaml", "status": "failed", "elapsed_s": 3.4,
   "failure": {"index": 1, "step_path": [1, 1], "cause": "...", "path": "use:piece_b.yaml > tap 'Pay'"}},
  {"name": "piece_c.yaml", "status": "not_run"}
]
```

`status` is `passed`, `passed_after_recovery`, `passed_with_failures`, `failed`,
`blocked`, `error`, `needs_recovery` (the paused piece) or `not_run` (after a stop).
`elapsed_s` is the time of this call. After a resume, the earlier pieces keep their
entries. A `starts_on` or `ends_on` failure is `failure.kind` `starts_on` or
`ends_on` on its piece. Recovery lists (`recovery_actions`, `skipped_steps`, ...)
name the piece in front of each path, for example `use:piece_b.yaml > tap 'B2'`.

**Continue on failure.** Add `continue_on_failure: true` to a suite (only a suite:
any other flow with it is an invalid flow). Then a failed piece is reported, and
the suite goes on to the next piece:

- a piece whose `starts_on` does not hold is `blocked` (its steps do not run), and
  the suite moves on to the next piece;
- a piece with no `starts_on` runs as usual;
- the run is `failed` if any piece failed or was blocked; `failure` is the first one.

With `recovery` on, a failed piece still pauses, so the failure can be fixed or
skipped first. An optional piece (`optional: true`) that fails is reported in
`optional_failures` and does not stop or block the suite.

**Cost.** `starts_on` reuses the UI tree that the last condition dumped. So in a
suite, `A.ends_on` followed by `B.starts_on` costs no extra dump. Any action step
(`tap`, `tap_any`, `set_text`, `scroll_to`, `press_key`, `launch`, `wait`, a gesture step, or a
fallback) makes that tree stale, and the next check dumps again. Flows without
`starts_on` or `ends_on` run exactly as before.

**Launching apps.** A piece that needs an app running says so with a `launch`
step rather than a precondition in its description:

```yaml
- launch:
    package: com.android.settings
    stop_first: false      # true: force-stop first
    clear_data: false      # true: pm clear first (needs an explicit device)
```

It starts the launcher activity like the `app` tool does, and waits until the app
is up.

A suite of three pieces, from [examples/flows/settings_suite.yaml](../examples/flows/settings_suite.yaml):

```yaml
name: settings_suite
description: Open Settings, read the Storage figure, toggle Wi-Fi off and on.
steps:
  - use:
      flow: open_settings.yaml       # ends_on: the Settings home screen
    name: open Settings home
  - use:
      flow: settings_storage.yaml    # outputs: storage_used
    name: read the Storage figure
  - use:
      flow: settings_wifi_toggle.yaml
      with:
        restore: true
    name: toggle Wi-Fi off and on
```

`open_settings` ends on the home screen. A piece that declares `starts_on` and
follows a piece ending on a screen check reuses that check's tree, so the
boundary costs no extra UI dump. Add `starts_on` to a piece to get the check; the
suite above only shows the wiring.

Recovery works on the link too: a `starts_on` or `ends_on` failure is a
`needs_recovery` result with `failed_step_index` `-1` (starts_on) or the step
count (ends_on). Retry re-checks the screen; `skip` moves past it (for
`starts_on`, the first step runs; for `ends_on`, the flow finishes).

## 14. Checklist before you commit a flow

- Starts on a known screen (a `wait_until` on that screen's element).
- Every label is exact, or uses `contains:` / `regex:` on purpose.
- No label is ambiguous on that screen (or it is a presence check).
- `set_text` values are ASCII.
- Every optional input has a `default:`.
- Every `${name}` is declared, captured, or in `on_error` as `flow_error`.
- `on_error` only cleans up and saves diagnostics.
- `validate_flow` returns `ok: true`.
- Callers branch on `ok`, not on `status == "passed"`.
