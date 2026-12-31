# Flow reference

The step vocabulary, matching rules, result model, recovery loop and
self-healing behaviour of the flow engine. For a walkthrough on writing flows
that hold up, start with [FLOWS.md](FLOWS.md); runnable examples are in
[examples/](../examples/README.md).

## Overview

A **flow** is a semantic automation script in YAML, with variables and control
flow, that the engine runs on one connected Android device.

**Two entry points, one engine.** `act` runs a list you pass inline (no file, no
setup) — that is the right tool for an ad-hoc sequence; `run_flow` runs a YAML
file — that is the right tool for a sequence you want committed, parameterised
and re-run. Both go through `flows/engine.py`.

## Flow search dirs

`list_flows`/`run_flow`/`validate_flow` resolve bare names against, in order:
`<cwd>/flows`, `~/.android-automation/flows`, and a `flows/` directory next to
the `android_automation` package (the repository root for a source checkout), when
they exist. A flow may also be referenced by file path.

With `ANDROID_AUTOMATION_FLOWS_DIR` set, that one folder is the only search dir,
and a bare name is found in any subfolder (`<name>.yaml` or `<name>/flow.yaml`).
Two files with the same name are an error that lists both paths. A relative `use`
target is still resolved next to the including flow first.

## Flow format

```yaml
name: add_items_and_check_total
description: Sign in, add items to a cart, verify the total
inputs:
  code: string            # short form: required string
  quantity:               # long form
    type: number          # string | number | bool (default string)
    default: 1            # a default makes it optional
vars:
  entered_total: ""       # defaults (captures add to these)
steps:
  - tap: { label: "Sign in" }
  - set_text: { label: "Access code", value: "${code}" }
  - wait_until: { element: "Cart", timeout_s: 15 }
  - repeat:
      times: 3
      do:
        - tap: { label: "Add item" }
  - capture:
      var: entered_total
      from: { label: "Total" }
  - assert:
      equals: { value: "${entered_total}", match: "regex:^\\d+\\.\\d{2}$" }
  - screenshot: { to: "cart_final.png" }
on_error:
  - screenshot: { to: "failure_${flow_error}.png" }
```

Optional top-level `covers:` (a list of path globs, relative to the git
repository root) names the sources a flow tests. Only the command line's change
selection reads it (see [FLOWS.md](FLOWS.md#from-the-command-line-and-ci)).

## Step actions

| Action | Config | Notes |
|---|---|---|
| `tap` | `{label}` or `{x, y}` | Resolve label → tap, or tap raw screen coordinates. Fails on ambiguity |
| `tap_any` | `{labels: [...]}` | Tap first label that resolves uniquely |
| `set_text` | `{label, value}` | Focus field by label/placeholder, type, dismiss keyboard |
| `scroll_to` | `{label, direction?, max_scrolls?, tap?}` | Scroll until label visible |
| `long_press` | `{label \| x, y, duration_ms?}` | Press and hold an element or a point (default 1000 ms). With a label it scrolls to it on failure |
| `swipe` | `{x1, y1, x2, y2, duration_ms?}` or `{direction, percentage?, duration_ms?}` | `direction` is the **finger** direction (`left` advances a carousel) — the opposite of `scroll`. Default 300 ms, 0.5 of the screen |
| `scroll` | `{direction?, container?, percentage?, speed?, anchor?}` | Semantic scroll; `direction` is where the content goes (`down` shows lower content). Opposite of `swipe` |
| `scroll_to_end` | `{direction?, max_scrolls?}` | Scroll until two swipes in a row change nothing (default 15 scrolls max) |
| `pinch` | `{direction?, x?, y?, percentage?, duration_ms?, steps?}` | Two-finger pinch at a point (default screen centre). `direction: out` spreads the fingers = zoom in; `in` = zoom out. Plain `input` has no multi-touch, so it registers a virtual touchscreen with Android's `uinput` command (no root; axes are screen pixels), drives two slots through `steps` interpolated frames over `duration_ms`, and removes the device on exit. Verified on the API 34 emulator in Google Maps (out zooms in, in zooms out). Needs the `uinput` command (Android 12+); fails with a clear `StepFailed` when it is missing or errors |
| `open_link` | `<uri>` or `{uri, package?}` | Open a deeplink (`am start -W -a android.intent.action.VIEW -d <uri> [package]`), quoted for the device shell. Fails when nothing handles it (`unable to resolve`) or `am` reports an error. When several apps handle the link the system chooser opens, so give `package` |
| `assert_log` | `<regex>` or `{pattern, tag?, package?, timeout_s?}` | Wait (default 10 s) for a logcat line matching the regex. See [Asserting on app logs](#asserting-on-app-logs) |
| `press_key` | `{key}` | BACK/HOME/ENTER/keycode |
| `wait` | `{seconds}` | Sleep |
| `wait_until` | `{element \| not_element \| screen_has \| var \| equals \| gone, timeout_s?}` | Poll condition |
| `capture` | `{var, from: {label}, attr?}` | Store element text into a var |
| `assert` | `{element \| not_element \| screen_has \| var \| equals}` | Fail flow if false |
| `screenshot` | `{to}` | Save PNG to artifacts dir |
| `log` | `{message}` | Note in the report |
| `repeat` | `{times, do}` or `{while\|until: cond, do, max_iterations?}` | Loop |
| `if` | `{condition, then, else?}` | Branch |
| `retry` | `{times, do}` | Re-run block until success |
| `use` | `{flow, with?}` | Compose another flow (params passed as inputs). The flow's `outputs:` come back as this step's `captures` |
| `launch` | `{package, stop_first?, clear_data?}` | Start the app's launcher activity, as the `app` tool does. Fails if it does not come up. Clears the tree the last condition dumped |

In `act`, `{wait_until}` and `{assert_log}` waits are clamped to `step_timeout_s`.

### Asserting on app logs

`assert_log` verifies things the screen does not show, such as a network call,
in an app that logs it. No proxy is needed.

```yaml
- tap: { label: "Sign in" }
- assert_log: { pattern: "<-- 200 .*/session", tag: "okhttp.OkHttpClient", package: "com.example.app" }
```

- Only lines logged since the run started are read: the outermost flow (pieces
  included) or the `act` call, by the device clock. A line logged by an earlier
  tool call does not count. The logcat buffer is never cleared.
- The regex is searched (`re.search`) in `tag: message`, without time or pid.
  `tag` must equal the line's tag. `package` keeps the lines of that app's main
  process, including a restarted one seen while waiting.
- Results and failures show the pattern and the match count, never the line.

The app has to log its requests, in debug builds only. With OkHttp:

```kotlin
if (BuildConfig.DEBUG) {
    builder.addInterceptor(HttpLoggingInterceptor().apply {
        level = HttpLoggingInterceptor.Level.BASIC   // method, URL, status, time
        redactHeader("Authorization")
        redactHeader("Cookie")
        redactHeader("Set-Cookie")
    })
}
```

Redaction covers headers only if they are listed, and never URLs or bodies. Keep
tokens out of query strings and do not use `Level.BODY` with real credentials:
anything logged can be read with `adb logcat`.

### Choosing one of several matches (index)

When a label matches more than one element, `index` picks one instead of failing.
Numbers are 1-based (`1` or `"first"` is the first, `-1` or `"last"` the last,
`-2` the second to last). Other values (0, booleans, floats, other strings) are
validation errors. A numeric string such as `"2"` is accepted, so `${var}` works.

```yaml
- tap: { label: "Add", index: "last" }
- capture:
    var: price
    from: { label: "Price", index: 2 }
```

- Order is top to bottom, then left to right. Elements whose vertical centre falls
  within the vertical span of the row's first element count as the same row.
- The index counts the same candidates that make a label ambiguous: the clickable
  matches when there are any, otherwise all matches.
- Without `index`, an ambiguous label still fails, so a new duplicate is never
  clicked silently. The ambiguity error suggests `index` and lists the matches.
- Out of range fails the step and reports the number of matches. It never falls
  back to another element.
- Only matches on screen count. For `scroll_to` the first screen where the label
  appears is used; if the index is out of range there, the step fails without
  scrolling on.
- `tap_any` takes `index` at the step level. It applies to each label: a label with
  fewer matches is skipped and the next one is tried.
- Presence conditions (`assert`, `wait_until`, `not_element`) do not take `index`.

**Top-level keys** (beside `name`, `description`, `inputs`, `vars`, `steps`, `on_error`):

| Key | Value | Notes |
|---|---|---|
| `starts_on` | one condition, e.g. `{element: "Home"}` | Checked once before step 0, no wait. Reuses the tree the last condition dumped. Failure: `failure.kind: "starts_on"`, `failed_step_index: -1` |
| `ends_on` | one condition, plus `timeout_s?` (default 10) | Waited for after the last step. Failure: `failure.kind: "ends_on"`, `failed_step_index` = step count |
| `outputs` | list of var names | Copied to the caller after a successful `use`. A var no step sets is an empty string (validate warns) |
| `max_steps` | positive integer | Size warning limit for this flow (default `ANDROID_AUTOMATION_FLOW_MAX_STEPS`, else 24). A warning, never an error |
| `continue_on_failure` | `true` / `false` (default) | Suites only (every top-level step a `use`). A failed piece is reported and the suite goes on; a piece whose `starts_on` does not hold is `blocked`. See FLOWS.md section 13 |

Warnings (in `validate_flow` and in the run's `warnings`): a flow over its step
limit; a used flow without `starts_on` or `ends_on`; an `outputs` var never
captured or set. None of them fails a run.

**Common step keys:** `name`, `optional` (true = record failure but continue),
`fallbacks`, `self_heal`, `goal`, `hint`. They are **siblings of the action**
(`- tap: {label: X}` then `optional: true` at the same indent), never inside its config:
placed inside, validation rejects the flow (`validate_flow` errors, `run_flow` returns
`invalid_flow`) naming the step, instead of silently ignoring the key.

**Variables and inputs** (`${name}`):
- A reference to an undefined variable **fails the step** (`failed`, `failure.kind:
  "unresolved_var"`, cause `unresolved variable ${x} in set_text.value`); it is never
  typed literally, never self-healed, and `retry` does not retry it. Defined means: flow
  `vars:`, declared/passed `inputs`, an earlier `capture`, and (in `on_error`)
  `flow_error` / `flow_error_cause`. A defined empty value is fine.
- Literal `${` is written `$${` (`"cost $${x}"` types `cost ${x}`). Rendering is one
  pass: a variable's value is never re-interpreted. Text like `${a.b}` (not a name) stays literal.
- Each step's config is rendered right before it runs, so a `capture` inside an
  `if`/`repeat`/`retry` block is visible to later steps in that block, every `repeat`
  iteration re-renders, and `while`/`until`/`if` conditions render at each evaluation.
  `wait_until` `var` conditions read the flow's vars.
- `inputs:` are enforced before the first step; failures return `status: "invalid_flow"`
  with `errors`. Short form `name: type` = required. Long form:
  `name: {type, default?, required?, description?}`; a `default` makes it optional,
  `required: false` without a `default` is rejected at validation (#48); give it `default: ""`.
  An input that has a `vars:` default also counts as satisfied. Types: `string` (any
  scalar), `number` (int/float or numeric text), `bool` (`true`/`false`); aliases
  `str`, `int`, `integer`, `float`, `boolean`. Values bind as strings (bool -> `true`/`false`).
  Undeclared inputs pass through unchanged. Precedence: `vars:` < input defaults < passed inputs.

**Match specs** (`var`/`equals` values): `regex:<pattern>`, `exact:<text>`, `contains:<text>`, bare = exact.

**Element labels** (`tap`, `tap_any`, `set_text`, `scroll_to`, `capture`, and the
`element` / `not_element` / `gone` conditions in `assert`, `wait_until`, `if`, `repeat`):
- A bare label matches an element's **full text or content-desc exactly**, case-sensitive,
  after trimming surrounding whitespace. `"Task"` does not match `"Tasks"` or `"task"`.
  Resource-ids are not matched by flows.
- Partial/pattern matching is opt-in with the same prefixes as match specs:
  `contains:Task` (case-sensitive substring) or `regex:^Tasks? \d+$` (`re.search`);
  `exact:` is accepted and equals the bare form.
- Text is tried before content-desc. If several elements match, `tap`/`scroll_to`/
  `capture`/`set_text` fail with an ambiguity error (use a more specific label)
  when the candidates are equally clickable (all clickable, or none).
  `tap_any` skips ambiguous labels; presence conditions pass if at least one matches.
- Clickability tiebreak: when several elements match but exactly one is clickable,
  the clickable one is chosen and the step gets a `note` such as
  `label 'Inbox' matched 2 elements; chose the only clickable one (bounds [..][..])`.
  The run result carries the same line, prefixed with the step path, in its
  `warnings` list (present only when non-empty). The step still passes.
- `set_text` only targets editable fields (highest priority first): a field that
  *contains* the matching label/placeholder (Compose renders it inside the field:
  the label node is a descendant of the EditText, or lies within its bounds as a
  sibling; failing full containment, a label that overlaps the field's bounds by at
  least 50% of the label's own area also counts, e.g. a Material3 floating label
  straddling the top border: the larger overlap wins, a tie is ambiguous; a
  non-editable container whose only editable descendant is the field also counts,
  provided it hugs the field (at most twice its area) and holds no other visible
  text; two fields containing the label fail as ambiguous); a field whose own
  text/hint/content-desc
  matches, or the editable field directly below a matching label (gap up to one
  field-height, horizontal overlap) or directly beside it on the same row (to its
  right, gap up to one field-height), with no other text/editable node in between.
  Otherwise the step fails with `no editable field for label '<X>'`. Headings and
  other non-editable elements are never typed into.
- Self-heal/fallback paths (derived `scroll_to`, explicit `fallbacks:`, recovery
  actions) use the same strict matching and label prefixes, so a failed strict tap
  never falls back to a substring match.
- If the UI tree cannot be read (device gone, uiautomator error), every screen
  condition (`element`, `not_element`, `gone`, `screen_has`, `wait_until`, `if`) and
  every label action fails the step with `screen could not be read`. It is never
  treated as "absent". The error carries the underlying cause. `wait_until` /
  `gone` / `not_element` fail immediately on an unreadable dump (no retry within
  the timeout).
- `screen_has: <text>` is intentionally a case-insensitive substring over all visible text.
- The interactive tools (`tap_text`, `search_elements`, ...) keep their tolerant
  matching; only flows are strict.

`run_flow` returns a per-step report with status, elapsed, captures, and nested
children for control-flow blocks. Artifacts (screenshots) go to
`~/.android-automation/artifacts/<flow>_<ts>/` unless `artifacts_dir` given.
`run_flow_with_recovery`, and `run_flow` when it returns `needs_recovery`, leave
out a step's `name`, `captures`, `children` and `fallbacks_tried` when empty.

## Outcome model (`run_flow` result)

Branch on the boolean `ok`; `status` says which kind of pass/fail:

| `status` | `ok` | Meaning |
|---|---|---|
| `passed` | true | Every step passed |
| `passed_after_recovery` | true | Passed, but the run needed recovery: a step was skipped, a `recovery_action` or `test_patch` was used, or a step self-healed (a fallback succeeded). Top level adds `recovered: true`, `recovery_actions` (`{step_index, path, action, params, ok, error?}`), `skipped_steps` (paths), `patched_steps` (`{op, step_index, applied}`), `self_healed_steps` (`{index, path, via}`), `rerun_blocks` (paths); only non-empty lists are present. Never reported as plain `passed` |
| `passed_with_failures` | true | Passed, but `optional: true` steps failed (`optional_failures` = count, `optional_failure_details` = list of `{index, action, label, cause, path}`) |
| `failed` | false | A non-optional step failed |
| `error` | false | The run could not complete: device unreachable (step timed out, or ADB already reports the device gone), nesting too deep |
| `needs_recovery` | false | Only when recovery was requested (`recovery: true`, `resume_from`, `run_id`, or `run_flow_with_recovery`); plain `run_flow` never returns it |
| `invalid_flow` | false | Failed validation before running |

Whenever `ok` is false the top level has `error` (the cause) and a `failure`
object: `index` (top-level step), `action`/`label`/`cause` (the **innermost**
failing step), `path` (nesting, e.g. `use:login > if > tap 'X'`), `step_path`
(indices along that path), and `kind: "device_unreachable"` for device loss.
Failing blocks (`use`/`if`/`repeat`/`retry`) keep their `children`.

`on_error` runs on `failed` and `error`; its outcome is the separate
`on_error: {ran, ok, steps, failure?}` and never changes the flow's status.
In `on_error`, `${flow_error}` is the flow name and `${flow_error_cause}` the cause.

The MCP result of a flow tool with `ok: false` has `isError: true`.
`recovery_context` is `null` unless recovery was requested.

## Recovery loop (`run_flow_with_recovery`, or `run_flow` with `recovery: true`)

Trust model: the threat is a runaway AI loop, not a hostile client. Resumable state
lives in a **server-side run record** (uuid `run_id`, vars, bound inputs, cumulative
patches, history, iteration count) in a bounded in-memory LRU registry (256 runs;
flooding evicts the oldest, a server restart expires all). The client sends back only
`recovery_context: {run_id}`. A whole `recovery_context` is accepted too; its vars, patches
and counters are ignored.

1. First call fails a step: `status: needs_recovery`, `recovery_context` (screen info,
   `run_id`, `failed_path`, `resume_scope`, informational `vars`) and `_recovery_guidance`.
   The resumed result carries `resume_from`: the index the call resumed at.
2. Call again with `recovery_context: {run_id}` plus `recovery_action` and/or
   `test_patch`. The run resumes at the failed step with the vars and inputs from the
   server record (the original inputs need not be re-sent). Resuming without a valid
   `run_id` (also plain `run_flow` with only `resume_from`), with an expired one, or one
   from another flow, fails with `run_id '<id>' not found: the server restarted, the run
   expired (only the last 256 runs are kept), or it was started by another client/process…`
   (kind `recovery_run`).
3. **Patches are run-only.** In a suite, `step_path: [piece, step]` alone (no `step_index`) edits a step inside a piece (FLOWS.md section 13). `test_patch` edits the in-memory flow (earlier patches are
   replayed from the record) and the patched flow is re-validated; recovery never writes
   the flow file. An invalid patch (an unknown op such as `set_assertion` — the error lists the supported
   ops — or a result that fails validation) fails the run (`failure.kind: "test_patch"`).
4. A `recovery_action` that returns `ok: false` is recorded in `recovery_actions` and the
   run ends `failed` (`failure.kind: "recovery_action"`).
5. **Iteration cap** (default 5, hard max 10, set by the first call's `max_iterations`):
   each resume increments the record's counter. Past the cap the run is `failed`, error
   `recovery iteration cap reached`, and the record stays exhausted: re-sending the same
   `run_id` fails again.
6. A failure inside a piece of a suite has `resume_scope: "piece_step"`: resume starts at the failed step of that piece (`failed_step_path`). Other failures inside a `use`/`if`/`repeat`/`retry` block have `resume_scope: "block"`:
   resume re-runs the whole top-level block (inner loop state is not resumable). The
   re-run is listed in `rerun_blocks` and counts as recovery. `skip` skips the whole block.

**Device loss:** each step has a wall-clock budget of `FLOW_STEP_TIMEOUT_S`
(default 120 s, env/config-file settable) plus any wait the step declares
(`wait`, `wait_until`). A step that exceeds it ends the run with
`status: "error"`, `failure.kind: "device_unreachable"` (optional does not mask it).
After `device_unreachable` the device state is undefined and a late action from the abandoned step may still land, so re-check device state before the next run. `on_error` is skipped in that case (`on_error: {ran: false, skipped_reason: "device_unreachable"}`).
**Fast path:** when ADB itself reports the device gone (`AdbError` "device '…' not found", "device offline", "no devices/emulators found", ADB connection refused/reset), the step fails at once with the same `error`/`device_unreachable` outcome (cause = the ADB message), without waiting for the step timeout or the tree-dump retries. "device not found", connection refused/reset/aborted, broken pipe, EOF and `AdbConnectionError` are immediate; "device offline" (also `device 'x' offline`) and "no devices/emulators found" get at most 2 retries 1 s apart (a reconnecting device) in the tree dump before the same outcome; "unauthorized"/"still authorizing" count as device loss too (cause = the ADB message). Interactive tools report it as error code `DEVICE_OFFLINE`, not `INTERNAL_ERROR`. This holds for tree dumps, screen conditions and tap/swipe/shell steps (`device_errors.is_device_unreachable`). A uiautomator failure on a live device stays a normal `failed` step ("screen could not be read").

```json
{"status": "failed", "ok": false, "error": "element 'Pay' not found",
 "failure": {"index": 2, "action": "tap", "label": "Pay",
             "cause": "element 'Pay' not found",
             "path": "use:checkout > if > tap 'Pay'", "step_path": [2, 0, 0]},
 "optional_failures": 0,
 "on_error": {"ran": true, "ok": true, "steps": [...]}}
```

## Self-healing

Flows try a fallback set before declaring a step
failed. With no explicit `fallbacks:`, the defaults are derived from the action:

| Action | Derived fallback |
|---|---|
| `tap` / `long_press` with a label (not x/y) | `scroll_to(label)`, then retry the tap |
| `tap_any` | `scroll_to` each of the first 3 labels, then retry |
| `set_text` with a label | `scroll_to(label)`, then retry the type |
| `assert` / `wait_until` / `scroll_to` | short `wait`, then retry |
| `wait` / `log` / `screenshot` / `capture` / `press_key` / `open_link` / `assert_log` / `swipe` / `pinch` / `scroll` / `scroll_to_end` / `tap` or `long_press` with x/y | none |

- Explicit `fallbacks:` wins when present.
- A derived fallback never performs the action itself — the engine retries the
  primary action, so a fallback that also tapped would tap twice.
- `self_heal: false` on a flow step opts out of derived fallbacks. In `act` that is the
  default for every step but `assert`; `self_heal: true` on a step opts back in.
- Fallbacks run only when the action fails — a passing step pays no extra device work.
- A healed flow step reports `(self-healed: ...)` in its detail.
- Derived self-heal scroll budget: up to 8 scrolls per `tap`/`set_text`/`scroll_to` fallback
  (`tap_any`: up to 3 labels x 8). It scrolls the live app, so steps that must not move the
  screen set `self_heal: false` (then no derived fallback runs at all).
- `recovery_action: {action: skip}` + `resume_from: N` resumes at `N+1` in both
  the flow engine. The skipped step is reported as `skipped`.
- A paused result carries each fact once: `prior_attempts` is the list of fallbacks
  tried (the failed step and the context do not repeat it), and `element` is left
  out when it only repeats `failed_label`.
- The flow recovery context is text-first: `error`, `ui_tree`, `current_activity`,
  `screen_description`, `failed_action`/`failed_label`, `failed_step_index`,
  `step_goal`, `step_hint`, `element`, `remaining_steps`, and `prior_attempts`
  (fallbacks already tried). `similar_labels` (only when non-empty) lists the
  on-screen labels closest to the failed one: a near match usually means the
  test's label is wrong; none means the screen itself differs. `step_goal` is
  the step's `goal` or `name`, so naming steps helps the agent judge intent.

