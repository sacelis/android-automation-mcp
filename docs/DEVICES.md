# Devices, sessions and leases

How the server chooses a device, how several clients or devices coexist, and how
to recover when a device is stuck.

## Choosing a device

For a call without a `serial` argument, the target is resolved in this order:

1. The call's own `serial` argument. Every tool accepts one, and it routes
   everything that call triggers (auto-wake, nested flow steps) without
   changing anything else.
2. The calling client session's own selection, made with `select_device(serial)`
   (only for clients that send a session id, see below).
3. The operator default: `ANDROID_SERIAL` (or `EMULATOR_SERIAL`), then
   auto-detection. Auto-detection prefers an online USB or Wi-Fi device
   over an emulator and returns an empty result, never a surprise emulator
   start, when ADB reports nothing.

`list_devices` shows everything ADB knows, with type, model, state, lease
status, and which device this session targets. A device in state `unauthorized`
needs you to accept the USB-debugging prompt on its screen.

Prefer `select_device` or a per-call `serial` over hardcoding `ANDROID_SERIAL`:
the variable overrides auto-detection and defeats the multi-device workflow. Wi-Fi
serials (`192.168.x.x:port`) change when DHCP leases change; USB serials are stable.

Wireless debugging: `adb connect <ip>:<port>`, or `discover_wireless_adb(ip=...)`
to find the port by mDNS and port scan.

### No device found

The server never starts an emulator on its own. With zero devices, tools fail
with guidance (`NO_DEVICE`). Connect a device, run `adb connect`, or start an
emulator yourself and call `list_devices`.

### Starting an emulator

`emulator(action="start")` boots an AVD on demand. It is always an explicit call,
never a side effect of another tool.

- It uses the Android SDK on this machine: `$ANDROID_SDK_ROOT/emulator/emulator`,
  then `$ANDROID_HOME/emulator/emulator`, then `emulator` on `PATH`. If none is
  found, set `ANDROID_SDK_ROOT` to your SDK.
- Pick the AVD with `avd=<name>`, or set `EMULATOR_AVD`. With exactly one AVD
  defined, that one is used. `emulator(action="list")` shows the AVDs.
- The emulator starts detached and the call waits for `sys.boot_completed` for at
  most `min(EMULATOR_BOOT_TIMEOUT, EMULATOR_START_DEADLINE)` seconds (default 90),
  so it never blocks past the client limit. The result `status` is `booted`
  (`serial` is ready), `booting` (still coming up, the emulator keeps running:
  confirm with `list_devices`) or `failed` (with `reason`).
  The emulator's output goes to `emulator-<avd>.log` in `SCREENSHOT_DIR`.
- `EMULATOR_EXTRA_ARGS` adds flags to every start, for example
  `-no-snapshot -gpu swiftshader_indirect`.
- `emulator(action="stop", serial=...)` runs `adb -s <serial> emu kill`.
- Set `EMULATOR_API_URL` only if you run your own HTTP service that starts
  emulators. When it is set, start and stop use that service instead. If the
  service errors, answers with no serial or a dead session (no pid), start falls
  back to the local SDK when one is found, else fails with that reason.

### Screen wake and power

Screen-dependent tools wake a sleeping device first (power key, dismiss keyguard,
home); on an awake device that is a no-op. A device with a PIN or password must be
unlocked by you (`input_pin` helps with numpad PIN screens). `emulator(action="setup")`
on a physical device extends the screen timeout and lowers brightness for the
session. `device_power(action="restore_timeout")` and `restore_brightness` undo that,
and the server also restores both for every device it touched when it exits normally.

## Several sessions, one server

Some clients (opencode, for example) give concurrent chat sessions in one project
a single shared server process. Two mechanisms keep them from stepping on each other.

1. **Per-device leases** give one process exclusive control of a device at a time.
2. **Per-session selection.** `select_device` stores the serial against the client's
   session id, taken from the request `_meta` (keys checked, in order:
   `ai.opencode/sessionID`, `mcp/sessionId`, `session_id`, `sessionId`,
   `client_session_id`). An unqualified call resolves against the caller's own
   selection, so another session's `select_device` is invisible to it.

```text
A: select_device({"serial": "emulator-5554"})   # A's default only
B: select_device({"serial": "30ac0fe"})         # B's default only
A: tap({"x": 540, "y": 1200})                   # goes to emulator-5554
B: tap({"x": 300, "y": 800})                    # goes to 30ac0fe
```

Behaviours worth knowing:

- **Unidentified callers.** A client that sends no session id cannot be matched to a
  selection. It keeps working while the process holds at most one selection; otherwise
  the call fails with `SESSION_REQUIRED` and asks for `serial`. It never inherits another
  session's choice.
- **Destructive calls need an explicit device when sessions are shared.**
  `install_apk` with `wipe_data` or `force_reinstall` (the default, since it uninstalls
  first) and `app(action="clear_data")` refuse an implicit device while more than one
  session is attached. Pass `serial` on the call (or on the enclosing `act` or
  `run_flow`).
- **Session state TTL.** `ANDROID_AUTOMATION_SESSION_TTL` (default 43200 s): a session
  that stops calling stops counting as attached and loses its selection.

## Leases

- A lease ties one device to one server process. It is taken on first access to the
  device or by `select_device`. A process may hold several leases and releases all of
  them on exit.
- **Heartbeat and TTL.** Every tool call refreshes the lease. After
  `DEVICE_LEASE_TTL` seconds (default 300) without a call, the lease can be reclaimed.
  Each lease records its holder's hostname; a waiter on the same host reclaims at once
  if the holder's PID is dead, while a waiter on another host (for example a container)
  falls back to the TTL.
- **Queue.** If another process holds the device, the call waits in a FIFO queue for
  about 30 s (`DEVICE_QUEUE_WAIT`), then fails with `DEVICE_BUSY`, including
  `queue_position` and `holder_pid`, so you can retry or choose another device.
- **`unlock_emulator`** force-releases the lease on the target device. Use it for a
  crashed session, not to take a device from a session that is still working.
- Flows release any lease they took when the run ends, whatever the outcome.

Lease files live in `DEVICE_LEASES_DIR` (default: a `.leases` directory next to
`SCREENSHOT_DIR`, so `/tmp/.leases` by default): one `<serial>.lock` and one
`<serial>.queue/` per device. They are coordination state, not secrets. **Every
process that may drive the same device must share this directory**, including
servers in other containers (mount it and set the same `DEVICE_LEASES_DIR`),
or they cannot see each other's leases.

Avoid killing the server process in the middle of a client session: most clients
register tools once at startup and do not re-register them if the server dies, so
calls fail until the client session is restarted.

## One pinned server per device

If you would rather not depend on session ids at all, run one server entry per device
and pin each one:

```json
{
  "mcpServers": {
    "android-emulator": {
      "command": "python3",
      "args": ["-m", "android_automation"],
      "env": {
        "ANDROID_AUTOMATION_PIN_DEVICE": "emulator-5554",
        "DEVICE_LEASES_DIR": "/tmp/android-leases"
      }
    },
    "android-phone": {
      "command": "python3",
      "args": ["-m", "android_automation"],
      "env": {
        "ANDROID_AUTOMATION_PIN_DEVICE": "30ac0fe",
        "DEVICE_LEASES_DIR": "/tmp/android-leases"
      }
    }
  }
}
```

`ANDROID_AUTOMATION_PIN_DEVICE=<serial>` hard-pins the process: it resolves only that
serial, `select_device` cannot switch it, and a call naming another device is refused
(`PINNED_MISMATCH`) with a pointer to the instance that owns it. With no pin and no
other routing, single-device setups behave as if none of this existed.

## Working with several devices from one session

```text
1. list_devices()                    see everything ADB knows and who holds leases
2. select_device(<serial>)           this session's default (acquires the lease)
   or pass serial=<target> per call  route a call without switching anything
3. use the normal tools
```
