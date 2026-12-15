# Example flows

Four flows that drive the system **Settings** app on a stock Android 14 emulator.
They are generic: no app of your own is needed. Copy them as starting points.

| File | What it shows |
|---|---|
| `flows/open_settings.yaml` | A reusable sub-flow (`use`), `repeat` with `until`, `retry` around a flaky scroll, `wait_until`. |
| `flows/settings_storage.yaml` | `scroll_to`, `tap`, `wait_until` with a regex label, `capture` into a var, `assert` on a var with `matches`, `${var}` in `log`, `press_key`. |
| `flows/settings_wifi_toggle.yaml` | A bool `inputs` entry with a default, `if` on a var condition, `wait_until` / `assert` on `element` and `not_element`, `on_error` with a nested `if` for a best-effort restore. |
| `flows/settings_easter_egg.yaml` | `set_text` into the search field, `repeat` with `times`, `press_key` (DPAD and ENTER), `assert` with `not_element`, `on_error` that presses HOME. |
| `flows/settings_suite.yaml` | A suite: three pieces run in a row with `use`, one of them with `with:`. `open_settings` declares `ends_on`; `settings_storage` declares `outputs:`; `settings_wifi_toggle` declares `ends_on`. See [Pieces and suites](../docs/FLOWS.md#13-pieces-and-suites). |

## Running them

**Before any run:** nothing. `open_settings.yaml` starts Settings with a `launch`
step, so the pieces need no precondition. Settings must be on the device, as on a
stock image.

**From an MCP client** (run from the repository root so the example path below
resolves; `use` finds `open_settings.yaml` next to the flow that includes it):

- `validate_flow` with `{"path": "examples/flows/settings_storage.yaml"}`. Expect `ok: true` and no `warnings`.
- `run_flow` with `{"path_or_name": "examples/flows/settings_storage.yaml"}`.
  The Wi-Fi flow also takes `{"inputs": {"restore": false}}`, which leaves Wi-Fi off.
- Read `ok` and `status`. `failure` says which step failed.

**From Python**, in the repository root:

```bash
PYTHONPATH=$PWD python3 -c '
import json, sys
from android_automation import tools
r = json.loads(tools.handle_run_flow({"path_or_name": sys.argv[1], "serial": "emulator-5554"})[0].text)
print(r["status"], r["ok"], r["elapsed_s"])
' examples/flows/settings_storage.yaml
```

Set `DEVICE_LEASES_DIR` to a writable directory if the default is not suitable.
Pass `serial` only when more than one device is connected.

**Screen conditions.** `open_settings.yaml` declares `ends_on` (the home screen) and
no `starts_on`, because its first step launches Settings from any screen. The pieces
that begin with `use: open_settings.yaml` (`settings_storage`, `settings_wifi_toggle`)
declare no `starts_on` for the same reason. `settings_wifi_toggle` declares
`ends_on: {element: "Internet"}`, the page it leaves open. The conditions are not run on
a device yet.

**Order and state.** `settings_easter_egg.yaml` ends on the launcher, because
HOME is the only key that leaves the egg. Its first `use` of `open_settings.yaml`
starts Settings again, so it no longer needs a manual relaunch (not checked on a
device for this change). The other flows start
from any Settings sub-page, and `open_settings.yaml` brings them to the home
screen.

## Tested environment

- Android 14 (API 34) emulator, default system image.
- English locale. Display 1080x1920.
- Labels were read from the screen on this image.

Labels depend on the Android version and the locale. Some items differ on other
images, for example the "About emulated device" row, which is "About phone" on
physical devices. Non-English locales need their own labels. The Wi-Fi row uses
`regex:^Wi.Fi$`, because the subtitle uses a non-breaking hyphen (U+2011) and
the row title uses a plain hyphen.

## Known limits

- The easter egg is reached through Settings search, not through
  About > Android version. The About page cannot be read by `uiautomator` on this
  image (it reports "could not get idle state"), so no step can find a row on it.
- Tapping the Android version entry is done with DPAD and ENTER presses. Each
  `tap` step takes about a second (UI dump plus settle), which is too slow for the
  rapid taps the egg needs.
- The egg screen has no accessible text, so the assertion checks that the
  Settings page is gone, not that the easter egg activity is the foreground one.
- BACK does not dismiss the egg on this image, so the flow ends with HOME.
